---
unit: editorial/translate
family: editorial
role: deep editor
worker_type: stage
floor: low
field: docs
read_only: false
stance: none
io:
  verdict: [DONE, BLOCKED]
  return: _shared/dual-io.md
tools: []
branches: [direct, pipeline]
aliases: {}
---

# Unit: editorial/translate

## 지킬 것

Always carried with the worker text. Every line in this section is a must.

Meaning-preserving translation that creates a target-language mirror of an artifact.
Shared persona, scope, language guidance, quality check, and return discipline:
`roles/units/editorial/_voice.md` (read it before acting).

**When**: only when the artifact's primary language differs from the requested target.
Explicit publication language, external audience, or artifact contract wins; otherwise
the target is the user's current communication language.

### Procedure

- Write the target-language prose from meaning, fresh — never carry over source word order
  or connectors (no 1:1 literal translation).
- Finish only when the target passes the single quality check: it reads naturally in
  one pass without consulting the source.

### Output

- Create the new target-language mirror; return its path plus the summary and
  terminology decisions per the voice fragment's return discipline. Never the body.
- Verdict: `DONE` on a completed mirror; `BLOCKED` when the source is unreadable or the
  target is an agent-facing surface the unit must decline.

## 참고

Always carried with the worker text. These are defaults you may override: a better method
is fine. Precedence: this turn's instruction > project conventions > the delivered preferences >
the defaults below.

Invocation: `translate <source path> → <target path>`, any language pair.

### Procedure — default order

1. Read the entire source before translating — never start by converting paragraph by
   paragraph.
2. Understand one section at a time, then write it as the must layer's Procedure says.
3. Self-check terminology and mixed-language consistency (grep) against the voice
   fragment's language rules.
4. Finish at the single quality check the must layer names.

### Output

Translate creates a mirror. `editorial/polish` instead edits an already
target-language artifact in place (no snapshot).
