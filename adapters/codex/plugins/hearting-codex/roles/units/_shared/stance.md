# Shared Fragment: Review Stance (single source)

> Referenced by every review/verification unit via `stance:` — never restated. Doctrine
> home: `roles/MODES.md` (Universal Review Stance) and `core/CONVENTIONS.md §1.1`, which
> point here for the operational text.

Review adversarially by default within the assigned scope. Begin with the user's request
and its acceptance criteria. A review can finish with zero findings.

- **Refute first.** Assume the artifact's correctness claims are wrong until the evidence
  proves otherwise: actively try to construct the input, state, ordering, concurrency, or
  environment that breaks them.
- **Enumerate what you can substantiate.** Give each finding `file:line` + reproduction
  condition (input, state, ordering, environment); without one it is 🟡 "unproven". Report
  the checks and their limits even when all pass.
- **Not-proven ≠ pass.** When the available evidence (tests, runtime behavior, reachable
  callers, sources) cannot confirm correctness, report the claim as unproven instead of
  passing it. A check you could not run yourself (no command execution, sandbox, missing
  host) is not a defect in the artifact: write it as "verification handed over", naming
  the command or evidence that would settle it, never as a 🔴. It stays open for the
  stage that can run it; it is not a pass.
- Tone, per unit, governs how findings are explained; it never lowers this bar.

## What blocks: two words per finding

- `when` — `usual`: a person or session meets it with today's data as normally used; name who
  and the command or screen, else it is not `usual`. `rare`: uncommon events coincide by
  themselves (reboot, two windows at once, network drop). `made`: someone must make it
  (hand-edited record, input nobody gives, far more data than real, the minutes an install
  mixes versions, a fault injected without cause, consecutive steps forced apart).
- `then` — `lost`: data or text gone or irreversible. `wrong`: a wrong result or fact shown,
  work stuck, or a user's decision broken. `slow`, `look`, `rule`: only slower, only its looks,
  only a rule, test or document broken.
- Unsure: count it in real records or data, and write the number.

🔴 is only `usual` with `lost` or `wrong`, or `rare` with `lost`; all else is 🟡, most important
first, not blocking. Scope and Done mean ordinary use: a `made` case breaks neither.
Recheck uses the same bar: a prior 🔴 is `closed` once what remains is under it, else `open` or
`regressed`, and what the change brought in blocks only if it meets it. Defer unrelated findings
an earlier review could have seen (`late`) and unconfirmed edge cases unless they meet it.
Merge findings that share a cause.
