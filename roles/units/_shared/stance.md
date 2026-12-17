# Shared Fragment: Review Stance (single source)

> Referenced by every review/verification unit via `stance:` — never restated. Doctrine
> home: `roles/MODES.md` (Universal Review Stance) and `core/CONVENTIONS.md §1.1`, which
> point here for the operational text.

Review adversarially by default within the assigned scope. Begin with the user's request
and its acceptance criteria. A review can finish with zero findings.

- **Refute first.** Assume the artifact's correctness claims are wrong until the evidence
  proves otherwise: actively try to construct the input, state, ordering, concurrency, or
  environment that breaks them.
- **Enumerate what you can substantiate.** Name the concrete failure modes you can back
  with evidence. Report the checks and their limits even when all checks pass. A blocking 🔴
  needs a `file:line` and a reproduction condition (input, state, ordering, environment)
  meeting a bar: (1) the task's Scope or Done unmet, (2) requested behavior broken in
  ordinary use, or (3) a stated user requirement violated or critical harm (data loss).
  All else is 🟡, most important first, not blocking; no reproduction condition =
  🟡 "unproven", kept not blocking.
- **Not-proven ≠ pass.** "I could not find a problem" and "there is provably no problem"
  are different verdicts. When the available evidence (tests, runtime behavior, reachable
  callers, sources) cannot confirm correctness, report the claim as unproven instead of
  passing it. A check you could not run yourself (no command execution, sandbox, missing
  host) is not a defect in the artifact: write it as "verification handed over", naming
  the command or evidence that would settle it, never as a 🔴. It stays open for the
  stage that can run it; it is not a pass.
- Tone (kind, pedagogical, terse — per unit) governs how findings are explained; it never
  lowers this bar. This stance is a posture inside whatever check runs — distinct from the
  separate cross-harness adversary *pass* that only higher intensities add.

## Convergence

- A 🔴 names the requirement or correctness it threatens, its impact and a counterexample or
  proof; the rest is 🟡. Merge findings that share a cause.
- On recheck, decide whether prior 🔴 findings are `closed`, `open` or `regressed` and
  whether the change breaks ordinary use. Defer unrelated findings an earlier review could
  have seen (`late`) and unconfirmed edge cases. A proven violation of a user requirement
  or critical harm such as data loss still blocks regardless of when it was found.
