# material — Authoring Residue & Merge Decisions (for review)

Sources merged per unit: `roles/modes/material/<mode>.md` (EN),
`adapters/claude/agent-modes/material/<mode>.md` (KO),
`adapters/claude/agents/material-team.md` (team router).

## Divergence left open

4. **Combined-PPTX wording variance.** pdf-extract/figure-gen sources allow "one
   combined PPTX when needed" produced by the unit; web-image-search KO
   (`agent-modes/material/web-image-search.md:52`) assigns the combined PPTX to the
   caller's batch utility. Kept per-unit as sourced; harmonize if desired.

## Team-file content re-homed elsewhere (not in any unit — needs a WS-B/C home)

5. **Mode-selection trigger table** (`adapters/claude/agents/material-team.md:24-32`):
   routing content. Unit purpose lines carry the semantics; the literal trigger
   phrasing should inform the entry-skill recipe/compose matching for the material
   family.
6. **Scope Boundary out-of-scope routing table** (`material-team.md:44-52`): the
   cross-family redirect list (refactor→dev, new-lib→dev, training→autopilot-code,
   wording→editorial, UI visuals→design maker, ml-debug→qa, data hygiene→qa
   data-curate). Unit-relevant slices are embedded in `figure-gen.md` and
   `data-script.md` (Scope Boundary sections); the full table is router doctrine for
   the entry skill/topologies.
7. **Cross-project profile preload block** (`material-team.md:54-63`): the team ran
   all four `mem profile` reads (01_paper_figure_style, 03_presentation_strategy,
   04_analysis_methodology, 05_domain_expertise) at start of ANY material work.
   Distributed: 01/03/05 → figure-gen; 04/05 → data-script. The three collector units
   (browser-fetch, pdf-extract, web-image-search) now read none — review whether
   pdf-extract should consume 01 (figure-style expectations for crop quality).
## Two-layer move, turn 9-3 (2026-11-25) — placement log: the five material units

No line removed; old `##` headings became `###` (a `###` inside figure-gen became `####`).
These units are tool contracts, so 지킬 것 is thick: everything that fixes what a run writes,
the limits (rate, timeout, concurrency, no login, no CAPTCHA solving), the cleanup rules, the
Return shape and the scope boundary. Headings that split across the layers are repeated in both.
`material/browser-fetch` — 참고: the Capabilities list and typical targets, Automatic Entry Point,
memory. `material/data-script` — 참고: the invocation line, the paper-table defaults (column
order, direction marks, row order, domain metric table, profile pointers), Automatic Entry
Points, memory; the one must kept from that section is "never evaluate a result from only one
group". `material/figure-gen` — 참고: the invocation line, `Branch: paper (defaults)` and
`Branch: presentation`, the profile pointers inside Spectrogram Integrity, the script-constant
defaults inside Script Convention, Automatic Entry Points, memory; the spectrogram law, the
metric/display band contract with `tools/figure-semantic-verify.py`, the output packaging
rule and Return are 지킬 것. `material/pdf-extract` — 참고: the cross-skill reuse note,
Automatic Entry Point, memory. `material/web-image-search` — 참고: Automatic Entry Point,
memory. The unit text of `browser-fetch` still tells the worker to clean up Chromium orphans
by process name; that is the unit's own text and was not changed.
