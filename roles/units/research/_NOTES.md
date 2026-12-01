# research family — authoring residue & merge decisions (for review)

Sources merged per unit: `roles/modes/research/<m>.md` (EN),
`adapters/claude/agent-modes/research/<m>.md` (KO),
`adapters/claude/agents/research-team.md` (team file). Items below are either
(a) provenance deliberately NOT placed in a unit body, or (b) merge choices
still open for review. Nothing was dropped silently.

## Not placed (needs a home or explicit retirement)

5. **Memory provenance refs**: KO fact-check cites memory file
   `feedback_factcheck_external_reverify.md`
   (`agent-modes/research/fact-check.md:21`) and the dated incident
   "2026-05-12 TF-Locoformer: card `IWAENC 2024` vs claim `IS 2024`, error
   survived two layers" (`fact-check.md:22`). Unit body keeps the generalized
   incident; date/paper/file pointers preserved here only.
6. **claim-verify design provenance** (`agent-modes/research/claim-verify.md:7`):
   ported from the built-in deep-research 3-vote adversarial verify; RE doc at
   `<nas-archive>/claude-meta-spec/reverse_engineering/deep-research.md`.
   External path, not restated in the portable unit.

## Open for review

12. **fact-check stance**: declared `stance: none` although it is a review
    unit — the verbatim-only contract ("no creative judgment") contradicts
    the stance fragment's construct-breaking-scenarios instruction. The
    not-proven ≠ pass principle survives locally as "a blank beats a wrong
    fill" + name-only-never-passes. Needs reviewer sign-off.
13. **read_only for review units**: plan-review/fact-check/claim-verify are
    `read_only: true` as NATURE despite writing `<!-- memo -->` annotations
    and review logs — annotation targets/log paths are node-granted
    write_scope, artifact substance is never altered. Flagging for validator
    semantics review (workstream B).

## Two-layer move, turn 9-1 (2026-11-25) — placement log: research/plan-review, research/research-survey

No line was removed; old `##` headings became `###`. `research/plan-review` — 지킬 것: the
ownership split with `qa/plan-review`, "annotate, never alter plan substance", the whole
Procedure (including the conditional auxiliary-arbiter step whose array length is gate-checked)
and both branches (focus-axis limit, all-axes default), the Knowledge Sources absence rule
(skip a missing directory; when all three are absent, say so in the report), plus the added
stance line. 참고: the proxy-role opening lines, the Knowledge Sources list, User Profile
Defaults, the closing explanation of multi-axis review, memory. The `Knowledge Sources` and
`Branch: default (all axes)` headings are repeated in both layers.

`research/research-survey` — 지킬 것: branch detection from the prompt's first line, the
Context Sources report duty (when every source is absent, say so), Language Rule, the search
tool contract (multi-query search that never deduplicates away repeat discoveries, the Sources
list with its endpoints, the 3-minute skip, the Scholar 3 s / 50 per day limit, the mandatory
`sleep 1` after each Semantic Scholar call), the analysis limits (paywall fast-detect with
"never WebFetch a likely paywall site", the 60-second per-paper timeout), the files each branch
writes (search output, MERGE mode, error handling and the `error` verdict, the per-paper card,
`chaining_results.md`, the loopback and file-isolation limits, the compile contents, the whole
report branch: file inventory, single source of truth, no fabricated citations, QA
cooperation), Return and the conditional auxiliary-arbiter rule. 참고: the Context Sources
reading order and profile preload, the search inputs, input type detection, merge and rank,
venue tiers, enrichment, the access ladder, reading depth and grades, chaining steps 1–5, the
code-search procedure, memory. Branch headings that split across the layers are repeated in
both. The report-duty sentence was cut from its Context Sources line at the sentence
boundary; no word changed (fix round 1, 2026-11-25). The per-branch reference loading in the
design ("참고 — <갈래>") needs a runtime that is not there yet, so the branch headings keep
their old titles.

## Two-layer move, turn 9-3 (2026-11-25) — placement log: research/fact-check, research/claim-verify

No line removed; old `##` headings became `###`. `research/fact-check` — 지킬 것: the scope
paragraph, the classification rule, the four verification rules, the output table and return;
참고: memory only. `research/claim-verify` (plus the added stance pointer line) — 지킬 것:
principles (default-refute, the votes the node launched, source quality × claim strength), the
input and cost gate with resume, the per-claim vote and its aggregation, the output table and
verdict mapping; 참고: the "Division vs fact-check" comparison and memory.
