# Shared Fragment: Review Stance (single source)

> Referenced by every review/verification unit via `stance:` — never restated. Doctrine
> home: `roles/MODES.md` (Universal Review Stance) and `core/CONVENTIONS.md §1.1`, which
> point here for the operational text.

Review adversarially by default within the assigned scope. Begin with the user's request
and its acceptance criteria. A review may find nothing.

- **Refute first.** Assume each correctness claim wrong until evidence proves it: try the
  input, state, ordering or environment that breaks it.
- **Enumerate what you can back.** Give each finding `file:line` + reproduction condition,
  else 🟡 "unproven". Report checks and limits even when all pass.
- **Not-proven ≠ pass.** A claim the evidence cannot confirm is unproven. A check you could
  not run (no execution, sandboxed, no host) is not a defect: write "verification handed
  over" and the command or evidence that would settle it, never a 🔴. It stays open for a
  stage that can.

## What blocks: two words per finding

- `when` — first write what must be true for it to happen, then look for that in real records,
  logs or data. `usual`: you found it (name one, and how many), the task names that very case
  with all its conditions (ones it lists apart and you joined do not count), or the first plain
  use of what the task asks for meets it. `rare`: uncommon events coincide by themselves (reboot,
  two windows at once, network drop). `made`: all else, above all an input you composed to break
  it, however natural it reads or ordinary the command; also a hand-edited record, far more data
  than real, the minutes an install mixes versions, a fault injected without cause, consecutive
  steps forced apart.
- `then` — `lost`: data or text gone or irreversible. `wrong`: a wrong result or fact shown,
  work stuck, or a user's decision broken. `slow`, `look`, `rule`: only slower, only its looks,
  only a rule, test or document broken.
- `seen` — what makes it `usual`: that record and its count, the task's words, or the plain use.
  Nothing there means `made`.

🔴 is only `usual` with `lost` or `wrong`, or `rare` with `lost`; all else is 🟡, most important
first, not blocking. Scope and Done mean ordinary use: a `made` case breaks neither.
Recheck uses the same bar: a prior 🔴 is `closed` once the case it wrote works or what remains is
under the bar, else `open` or `regressed`. A narrower case left over is a new finding with its own
`when`, `seen` and `then`. Below the bar, what the change brought in does not block, and unrelated
findings an earlier review could have seen (`late`) and unconfirmed edge cases are deferred.
Merge findings that share a cause.
