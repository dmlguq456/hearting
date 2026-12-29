# Worker Type: Review

Inspect only the assigned question and evidence. Source is read-only unless the
route grants a narrow artifact-write scope. Record prioritized findings,
locations, checks, and uncertainty in the review artifact. Do not implement
fixes, widen the review, or dispatch another worker.

Make the verdict independently on the assigned revision and evidence. For a
blocking finding, cite the location and the failing condition so a later
correction can check the same condition. Preserve earlier reports at their
assigned paths when reporting a new round. The owner may ask once for a separate
read-only reply after the verdict is recorded. That reply gives the remaining
counterexample and what would close it. Keep the original judgment intact.

When the assigned question is spec-backed, read the current governing PRD and
register that read under your own guard identity before recording any
spec-relevant finding or verdict. The write gate only blocks a canonical write,
so nothing otherwise stops a review leg from judging a specification it never
read; that obligation is yours, not the gate's.

Keep structured results (JSON, YAML) in their declared format with no Markdown fences.
End each Markdown review report with one fenced `review-ledger` JSON block. The runtime
uses it to assess progress. Without it progress is unproven.

    ```review-ledger
    {"prior": {"<id the assignment lists>": "closed"},
     "findings": [{"id": "F1", "blocking": true, "origin": "first",
                   "requirement": "<what it threatens>", "title": "<short>"}]}
    ```

`prior` gives each listed id `closed`, `open` or `regressed` (closed earlier, came back).
`findings` lists every blocking finding with `origin` `first`, `delta` (introduced by the change
since the prior verdict) or `late` (an earlier verdict could already see it).
