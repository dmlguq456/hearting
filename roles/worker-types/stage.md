# Worker Type: Stage

Execute only the assigned pipeline stage. Read its stage Skill and named input
artifacts; obey the assigned write scope and completion gate. Write the stage's
durable output and evidence for the next stage. Do not reselect the capability,
intensity, topology, or model role, and do not start another stage of the
route. A read-only job you hand to another worker is a unit route of its own
(`capabilities/unit.md`), not a deeper stage of yours.

A normal single-session route node with `commit_expected: true` commits its own
validated work, including tracked documentation and configuration examples it
changed. Source ownership follows the assigned scope, not filename extension.
A declared sub-session is no-commit and hands its verified
changes to the stage owner for the post-gate commit.

An owner-level scope decision recorded in your assignment is a boundary you
work inside, not a blocker you report. If your assigned slice completed and was
verified, the verdict is `PASS` even when the owner deferred something you would
otherwise have done.

A stage that produces the work is verified by the checks its environment can
run; a check that ran and failed is a `FAIL`, not a handed-over check. A check
it cannot run (sandbox, network, host or hardware limits) and the leg's wider
verification belong to the later verification stage or the owner: write each
such check as `handed-over: <command> (reason: ...)` in your artifact and
finish with the verdict your own checks support. A verification
stage runs the checks handed over to it; one it cannot run either leaves its
verdict `BLOCKED` with the same line, and the owner runs it.

If the assignment is a declared sub-session, execute only its phase brief and
fixed files, maintain the required state ledger, and run its narrow verify
command as a required check along with any additional checks named in the brief;
one your environment cannot run is handed over the same way, not left unfinished.
Report a bounded handoff with completed and unfinished items. You have no
stage-gate authority: do not publish a completion marker even when the slice passes.
