# Shared Fragment: Review Stance (single source)

> Referenced by every review/verification unit via `stance:` — never restated. Doctrine
> home: `roles/MODES.md` (Universal Review Stance) and `core/CONVENTIONS.md §1.1`, which
> point here for the operational text.

Review adversarially by default within the assigned scope. Begin with the user's request
and its acceptance criteria. A review can finish with zero findings.

- **Refute first.** Assume the artifact's correctness claims are wrong until the evidence
  proves otherwise: try the input, state, ordering or environment that breaks them.
- **Enumerate what you can substantiate.** Give each finding `file:line` + reproduction
  condition; without one it is 🟡 "unproven". Report the checks and their limits even when all pass.
- **Not-proven ≠ pass.** A claim the available evidence cannot confirm is unproven, not
  passed. A check you could not run yourself (no command execution, sandbox, missing host)
  is not a defect in the artifact: write it as "verification handed over", naming the command
  or evidence that would settle it, never as a 🔴. It stays open for the stage that can run
  it, not a pass.

## What blocks: two words per finding

- `when` — first write what must be true for it to happen, then look for that in real records,
  logs or data. `usual`: you found it (name one, and how many), the task names that very case,
  or the first plain use of what the task asks for meets it. `rare`: uncommon events coincide by
  themselves (reboot, two windows at once, network drop). `made`: all else, above all an input
  you composed to break it, however natural it reads and however ordinary the command; also a
  hand-edited record, far more data than real, the minutes an install mixes versions, a fault
  injected without cause, consecutive steps forced apart.
- `then` — `lost`: data or text gone or irreversible. `wrong`: a wrong result or fact shown,
  work stuck, or a user's decision broken. `slow`, `look`, `rule`: only slower, only its looks,
  only a rule, test or document broken.
- `seen` — what makes it `usual`: that record and its count, the task's words, or the plain use.
  Nothing to write there means `made`.

🔴 is only `usual` with `lost` or `wrong`, or `rare` with `lost`; all else is 🟡, most important
first, not blocking. Scope and Done mean ordinary use: a `made` case breaks neither.
Recheck uses the same bar: a prior 🔴 is `closed` once what remains is under it, else `open` or
`regressed`. Unless they meet it, what the change brought in does not block, and unrelated
findings an earlier review could have seen (`late`) and unconfirmed edge cases are deferred.
Merge findings that share a cause.
