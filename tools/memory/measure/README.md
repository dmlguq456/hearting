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

## Personal examples: evidence and judged outcomes

`examples_measure.py` is a separate, opt-in measure; the existing reach scores
and runtime are unchanged. It reads inputs in place, does not run `mem`, and
prints fixed field names and counts only. It never writes a sample or copies a
transcript. Do not put personal text, record IDs, queries, session identifiers,
or source paths in the judgment file or a report. Inspect originals privately;
use the counts, not excerpts, for a shareable report.

```sh
python3 tools/memory/measure/examples_measure.py inspect \
  --worker-jobs <dispatch-jobs-log> --worker-attempt <attempt> --codex-transcript <codex-jsonl>
python3 tools/memory/measure/examples_measure.py score <judgments-json>
```

Either inspect input may be omitted. Worker delivery requires a fresh, started
registered attempt, a kept prompt whose digest matches the registry, and its
sealed route and request. The scanner checks the route hash and locates the
launcher bootstrap after the exact assembled request for stages, or after the
sealed intent (owner) or the launcher safety and call text (independent unit),
immediately before an assignment matching the sealed request. Only these
unambiguous assembly forms are supported; other forms are unknown. A title row
there is a candidate delivery, not proof of relevance or of opening. It also
supports a bootstrap containing examples without a preference block. A missing
or damaged input, resumed session, missing provenance, ambiguous boundary or
unavailable sealed route is `worker_first_instruction_unknown`, never a zero
delivery. `--worker-prompt <kept-first-instruction>` can inspect an unverified
file, but its delivery is always unknown: a request can quote any heading.
Existing `reach_measure.py count` finds registered worker inputs and reports
unreadable ones, but its preference-block extraction cannot measure these titles.

The Codex reader counts direct, single `mem show <id> [--no-touch]` and
`mem examples <context> [--topic ...] [--open <id>]` commands in
`response_item` `function_call` rows for `exec_command`, paired by call ID
with `function_call_output`. The parser accepts a native result object, its JSON
string encoding, or the supported completed textual envelope with `Output:` or
`Final output:` after the exit status. It also reads registered Codex worker
`item.started` / `item.completed` command-execution events, accepting a direct
command inside one literal `/usr/bin/zsh -lc` wrapper without executing it.
The nonempty matching ID, command and terminal state must agree; missing starts, duplicate
or conflicting events remain unknown, and a start without completion is unpaired.
A `failed` terminal state counts as failure only with a valid nonzero exit code;
contradictory or missing exit evidence remains unknown, including a failed status with zero exit.
Running, explicitly truncated and unknown formats are unknown. The original-token-count
field alone does not indicate truncation; explicit truncation markers and flags do.
A literal copy of a tool cut marker in an example is indistinguishable from a cut
and remains unknown. A successful open requires zero exit, the exact requested ID
in the personal-example heading and a nonempty complete-line body. An ordinary
memory show cannot establish example access. Empty, nonzero, incomplete, unknown
or unpaired results are separate. These are command events, not distinct people,
examples, tasks, or applications. Manually check the command's origin, context,
result and chronology: tests, documents, measurement, quoted shell commands,
resumes and repeated calls are not independent voluntary use. A result header
alone is not a relevance or application judgment. Pipelines, compound commands,
scripts, aliases, other tool names, asynchronous outputs, truncated logs and
unsupported formats may be missed. When inspecting a synthetic compound-command
sample separately, report matched call/result, exact ID, example header and body
traces as observations, not direct-command successes; a pipeline can hide failure
or truncate output. Claude and OpenCode command/result transcripts are not parsed
here. No supported command evidence is not a zero rate, and no data is not a
zero rate. Do not infer that this reader covers all Codex tool forms.

For a reproducible sample, define the time window, eligible work and selection
rule in advance; count unreadable and excluded inputs separately. Sample work
units, deduplicating retries and resumes, and inspect originals in place. For
each unit, first establish whether any **visible and relevant** example existed
at that time. Current database state alone is not historical evidence. `none`
requires evidence of an empty eligible inventory; `relevant` requires a
historical, context-and-audience eligible example and a relevance judgment;
otherwise use `unknown`. A person without an example is not a failure.

Independently compare the task, title and open result with the actual subsequent
work product or action. `applied` requires a successful relevant opening before
the result, a specific correspondence to the example in the independently
observed result, and evidence that the correspondence was prompted by the
opened example rather than an existing instruction, task text, or coincidental
behavior. If that causal distinction cannot be supported, leave it at `opened`
with `insufficient`. A title, an instruction to open, a citation, a test or a
measurement command alone cannot establish application. A failed or empty open
is not `opened`. Do not infer non-use from missing records.

Enter one row per selected work unit, using only the closed vocabulary below.
Keep any private evidence pointers separately, outside reports and repositories,
under existing local privacy controls; they are not an input to `score`.
The example is entirely synthetic:

```json
{"samples": [
  {"inventory": "none", "reach": "unknown", "source": "none", "coverage": "complete", "lookup_source": "none", "lookup_initiative": "not_looked_up", "open_initiative": "not_opened", "use_evidence": "not_assessed"},
  {"inventory": "relevant", "reach": "title", "source": "automatic_worker", "coverage": "complete", "lookup_source": "none", "lookup_initiative": "not_looked_up", "open_initiative": "not_opened", "use_evidence": "insufficient"},
  {"inventory": "relevant", "reach": "opened", "source": "main_lookup", "coverage": "complete", "lookup_source": "main_lookup", "lookup_initiative": "voluntary", "open_initiative": "voluntary", "use_evidence": "insufficient"},
  {"inventory": "relevant", "reach": "applied", "source": "worker_lookup", "coverage": "complete", "lookup_source": "worker_lookup", "lookup_initiative": "directed", "open_initiative": "directed", "use_evidence": "corroborated"}
]}
```

- `inventory`: `none`, `relevant`, or `unknown` as above.
- `reach`: highest supported outcome: `not_found`, `title`, `opened`, `applied`,
  or `unknown`. Only use `not_found` with confirmed relevant historical
  inventory and complete observation of the eligible work; otherwise use
  `unknown`. `none` and unknown inventory always have unknown reach.
- `source`: `automatic_main`, `automatic_worker`, `main_lookup`, `worker_lookup`, `none`, or
  `unknown`; for a reached outcome choose the source of that outcome. This is a
  judgment of origin, not something the transcript parser proves. A direct `show`
  opening is `main_lookup` or `worker_lookup` for its actor even when no search
  occurred; set `lookup_source=none` and `lookup_initiative=not_looked_up`.
- `coverage`: `complete` or `incomplete` for the observation window. A missing
  transcript, inaccessible result or unknown window is incomplete.
- `lookup_source`: `main_lookup`, `worker_lookup`, `none`, or `unknown` for
  the particular lookup being judged. It is independent of `source`, the actor
  responsible for the highest outcome: the main session can search, then a worker
  can open; automatic worker delivery can also precede a separate main search.
  When there are multiple lookups, define the selection rule in advance and
  record one selected lookup per work unit; do not treat the cross-tab as a
  count of every lookup event.
- `lookup_initiative`: `voluntary`, `directed`, `unknown`, or `not_looked_up`.
  Record what prompted that lookup separately from any later opening. Use
  `not_looked_up` only with `lookup_source=none`, and `unknown` with an unknown
  lookup source. A known main or worker lookup has one of the first three values.
- `open_initiative`: `voluntary`, `directed`, `unknown`, or `not_opened`.
  Judge the opening's cause separately from its outcome: an instruction to open
  makes it `directed`; evidence insufficient to distinguish the cause is
  `unknown`. Use `not_opened` unless the outcome is `opened` or `applied`.
- `use_evidence`: `corroborated`, `insufficient`, or `not_assessed`. Only
  `applied` accepts `corroborated`, and it requires it.

`score` validates the vocabulary and contradictions and prints counts. Its
`no_samples` status is distinct from samples with unknown evidence; the
`known_relevant_outcomes` denominator includes only the four judged outcomes,
not empty inventories or unknowns. Report each category, source, coverage and
unknown count beside any derived rates. The cross-tab
`lookup_by_outcome_source_initiative` uses `lookup_source` and retains lookup
initiative at the title stage as well as at later stages; `open_by_outcome_source_initiative` keeps
main and worker openings, their initiative and final outcome together. A sampled review is evidence about that
sample, not an estimate of all work unless its sampling design supports one.

A synthetic comparison of application: a generic filing task leaves the order
of two labels unspecified. An opened example gives a distinctive order, and the
subsequent artifact uses that order with independent evidence connecting the
choice to the opening: a reviewer may judge `applied`. If the original task
already specifies the same order, the matching artifact does not establish that
the example caused it; without further evidence leave `opened` and
`use_evidence=insufficient`. Both examples are hypothetical and contain no
personal material.
