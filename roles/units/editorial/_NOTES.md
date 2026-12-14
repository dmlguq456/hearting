# editorial — authoring residue (review required; nothing here may drop silently)

Sources merged: `roles/modes/editorial/{translate,polish,review}.md` (EN),
`adapters/claude/agent-modes/editorial/{translate,polish,review}.md` (KO),
`adapters/claude/agents/editorial-team.md` (team file). Items below found no home in
the units/_voice or were resolved with a judgment call.

3. **Session-start reads not placed.**
   `editorial-team.md:103-105`: read the runtime adapter bootstrap (CLAUDE.md) and
   `README.md` at session start. This is dispatch-kernel/worker-bootstrap territory,
   not unit persona; confirm the kernel overlay covers orientation reads. (The
   profile reading list from `:106` WAS placed → `_voice.md` Knowledge sources;
   it now arrives as delivered preferences.)

6. **Catch-net ownership pointer generalized.**
   KO `agent-modes/editorial/polish.md:36` cites `skills/draft-strategy/SKILL.md`
   sections ("Paragraph Cohesion Pre-Check", "Natural-integration rule for paper-body
   mutations", "Tone Auto-Detection") as the author-stage owner of cohesion/tone.
   `_voice.md` keeps the ownership statement abstractly ("drafting/strategy stage");
   the concrete skill-path/section references were dropped for path stability. Review
   whether an explicit cross-ref should return once draft-strategy's post-migration
   home is fixed.

9. **Team-file routing triggers now entry-skill duty.**
   `editorial-team.md:3` description carried routing triggers ("final passes on
   autopilot-draft, autopilot-research, code-report, audit reports, draft-strategy,
   user-facing plan mirrors"). Surfaces are preserved as scope guidance in `_voice.md`;
   the ROUTING behavior (when a pipeline appends an editorial node) must be realized by
   entry recipes (WS B) — units themselves never route.

## Two-layer pilot (2026-11-18) — placement log: editorial/report

The body is split into `## 지킬 것` and `## 참고`. **No line was removed**; the `## Contract`
heading became `### Contract`. 지킬 것: the purpose paragraph and every Contract bullet except
voice (source description carried into summaries, no new QA, status as a read projection,
remaining risk, format follows precedent, write to the assigned path). 참고: the voice bullet
only (`_voice.md` is not carried by the runtime, so the path is a pointer, not a must).

## Two-layer move, turn 9-2 (2026-11-25) — placement log: editorial/polish, editorial/translate, editorial/review

No line removed, old `##` headings became `###`. These three units are short and every
section is a gate, a scope rule or an output rule, so the 참고 is thin: `polish` and `review`
keep only the `Invocation:` line there, `translate` also keeps the closing note on how it
differs from `polish` (the `Output` heading is repeated in both layers). Everything else,
including the "read `_voice.md` before acting" pointer and the invocation gate, is 지킬 것. `editorial/review` gains the one stance pointer
line. `_voice.md` is still not carried by the runtime; no line of it was copied into a unit
(that would add worker text), the pointers stay as they were.

## New unit (2026-11-27) — editorial/write

Routing redesign piece 11, the writing half. Written new from the design's must lines, not
mined from a legacy source, so nothing was moved here. It takes the draft-production node
of `autopilot-draft` (was `research/research-survey`) and the apply node of `autopilot-apply`
(was `dev/refactor`). Neither old unit carried text for drafting or applying a document
revision, so neither body changed. `_voice.md` is pointed at only for its audience-language
section: its content boundary ("must not change claims …") is polish's rule, not a drafter's.
