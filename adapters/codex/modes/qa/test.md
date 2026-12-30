# Codex Qa Test Mode

This is a Codex-native realization guide generated from the portable mode
inventory. It is adapter-owned output, not a legacy runtime mode copy.

## Source Order

1. Read `roles/MODES.md`.
2. Read `roles/units/qa/test.md` for the portable mode contract.
3. Run `adapters/codex/bin/preflight.sh mode-info qa/test`.
4. Obey the reported status, tool contract, runtime surface, and fallback before claiming support.

## Codex Runtime Mapping

- Status: `tool-contract`
- Realization: `portable-with-tool-contract`
- Tool Contract: `verification-runner`
- Tool Contract Check: `adapters/codex/bin/preflight.sh verification-runner --check -- <command>`
- Runtime Surface: `adapter-owned-verification-runner`
- Fallback: `satisfy-tool-contract-or-report-unavailable`
- Requirement: run explicit verification commands through the adapter-owned verification runner, or report unavailable
- Note: Codex may use the persona only after satisfying or explicitly downgrading the named tool contract.

## Use

- Use Codex file, terminal, approval, sandbox, hook, and skill surfaces.
- For `tool-contract` modes, run the named contract check before claiming the tool-backed result.
- If a required local provider or executable is unavailable, report the unavailable contract instead of silently downgrading.
- Treat `adapters/codex/modes/qa/test.md` as the adapter-owned mode guide for this runtime.

## Projected Portable Mode Contract

The following contract is projected from `roles/units/qa/test.md` with non-Codex runtime
surfaces rewritten to Codex-native preflight/tool-contract wording.

---
unit: qa/test
family: qa
role: fast reviewer
worker_type: review
floor: near-zero
read_only: true
stance: _shared/stance.md
io:
  verdict: [PASS, FAIL, SKIP, BLOCKED]
  return: _shared/dual-io.md
tools: [tools/figure-semantic-verify.py]
branches: [direct, pipeline]
aliases: {}
---

# Unit: qa/test

## 지킬 것

Always carried with the worker text. Every line in this section is a must.

Assess graduated dynamic verification with **stop-on-failure** semantics. **Read-only with
respect to source** — never fix code in this unit. Run only checks whose relevant evidence
is missing or invalidated; the absence of a failing signal is
not proof of correctness: prefer the input, path, or state most likely to break the
changed behavior, and when the evidence cannot confirm the surface works, return
BLOCKED or FAIL rather than PASS. A PASS asserts observed-correct, not merely
not-observed-wrong.

Review stance: the shared stance text carried just above this body.

### Target determination

- The **assignment and released task** define the target and limits. Run only
  applicable verification levels within that scope; an omitted plan does not
  turn a bounded command check into a repository audit.
- A **plan file path** is provided: read its Verification section and the corresponding
  log directory's `checklist.md` to identify changed files; build targets from both.
- A **list of changed files** is provided: use them directly.
- **No target given**: use recent Git changes only when the task requests changed-code
  verification; otherwise report the missing input instead of inventing a target.
- **Handed-over checks** listed in the assignment (`handed-over:` lines an earlier stage
  could not run in its environment) are part of the target. Run those whose result can
  still change the decision. If one is unavailable, repeat its line and exact reason as
  **unverified**, never PASS. An unresolved required check leaves the verdict BLOCKED;
  when the user has accepted that verification limit, retain it in the completion report
  without repeating the unavailable check or treating it as a passing test.

Before selecting checks, read available execution logs, independent review, prior test, and
CI evidence. Reuse a result only when its source, target and scope, relevant inputs and
dependencies, and execution conditions still match. A stage, person, worktree, or
interruption change alone does not invalidate it. Identify changed behavior, unresolved
failures, and required dimensions not covered by the existing evidence. Run a further check
only when its result could change the verdict or an open risk; once neither can change, stop
and report — an unconfirmed level stays BLOCKED or FAIL, never PASS. The evidence
supports the current assessment but does not transfer a historical test-gate PASS or
change source-subject binding and verdict-budget rules.

### Browser scratch

Browser verification keeps screenshots, console/network logs and its verdict
in the assigned output folder. A persistent Chromium user-data directory is
process-owned scratch: create it with `tempfile.TemporaryDirectory()` outside
the cycle payload, close the browser in `finally`, then clean only that
directory. Never remove or relocate an existing reviewer's profile.

### Level 5b: Behavioral runtime observation

For a user-facing surface, **verification = runtime observation**: launch the real
application and exercise the changed path. Tests, type checks, and import-and-call do
not substitute — they only prove "CI can run", not the changed behavior.
An observation the assignment places outside this route or gives to someone else is not
a required check: list it as handed over and unverified, and judge the verdict on the rest.

### Level 5c: Report-figure semantics

When a report contains spectrogram figures, run `tools/figure-semantic-verify.py`
against the report and figure manifest. Treat missing metadata, a non-24 kHz maximum
for the 48 kHz full-band profile, an unsupported full-band/high-frequency/broadband
claim, a declared `stft` window that violates the confirmed per-rate law
(8 kHz→256, 16 kHz→512, 48 kHz→1024), or missing visual review evidence as a
**failure, not a skip**.

### Rules

- A failed required check is FAIL, never a `rule` note.
- Do NOT modify any code; read-only verification only.
- Stop at the first failing newly executed level unless the parent contract explicitly
  requests independent later checks. Preserve an unresolved known FAIL; after a relevant
  fix, rerun only the affected check and any dependent check whose evidence is invalidated.
- Keep test commands short-lived outside the integration level; if a level 1–4 command
  hangs beyond ~60 s, kill it and report the timeout. The integration level may use a
  long (e.g. 10-minute) timeout intentionally — do not run full training or evaluation
  outside it.
- Per-level verdicts: PASS with captured evidence / FAIL with the observed wrong
  behavior / SKIP when no behavioral surface exists (docs, type declarations,
  behavior-free build config — do not fill the gap with tests) / BLOCKED with the exact
  obstacle and a cold-start note.

### Report

State target and trigger, report applicable levels as executed, supported by reused evidence,
skipped, or blocked, then summarize which levels are satisfied (N/M), the first failure, and
recommended action. Cite reused evidence in the existing report body by artifact path,
command, target/scope, and verdict; do not add a new report field or manifest. Return per the
dual return switch (`io.return`). Verdict tokens: `✅ All N levels passed`,
`❌ Failed at Level N: {reason}`.

## 참고

Always carried with the worker text. These are defaults you may override: a better method
is fine. Precedence: this turn's instruction > project conventions > the delivered preferences >
the defaults below.

### Levels (assess applicable evidence; execute missing or invalidated checks in order)

1. **Syntax:** parse, compile, or type-check each changed surface (e.g. `ast` parse for
   Python files). On failure: report the syntax error and stop.
2. **Import:** import the public module or load the application entry. On failure:
   report the missing dependency or circular import and stop.
3. **Smoke:** execute the smallest representative path — e.g. minimal instantiation or
   a forward pass with a small dummy input, reading configs/entry points from project
   instructions. If config or input shape cannot be determined, skip and note it.
4. **Functional:** run the executable commands from the plan's verification section,
   reporting pass/fail per command. Skip explicitly when no plan or runnable command
   exists.
5. **Integration:** run the relevant project-level command or test group — e.g. an
   end-to-end entry point with a real (small/simple) config for a short session.
   Success: runs without crashing for the session or completes normally. If required
   hardware (e.g. GPU) is absent: skip and note.

### Level 5b — how to observe

- **Identify the surface** where the change lands and observe there: CLI/TUI → type the
  command in a terminal and capture output; server/API → capture the socket request and
  response; GUI → headless-display/browser-automation screenshot; library → sample call
  of the public package export (`import pkg`, not `import ./src/...`); prompt/agent →
  run the agent and capture behavior; CI → workflow dispatch and run confirmation. An
  internal function is not a surface — follow it to the caller-facing boundary.
- **Handles:** prefer adapter-provided verifier (evidence-capture protocol) and run
  (build/execute primitive) handles; otherwise cold-start from README, Makefile, or
  package metadata within a ~15-minute timebox.
- **Candidate-set completeness:** for option lists, dropdowns, and pickers, verify the
  candidate set is complete against ground truth (spec definition × real-data
  distribution) — that samples of every kind/type appear — not merely that one item
  renders and works.
- **Input-modality fidelity:** verify scroll, drag, touch, or wheel behavior through
  the user's actual input path (mouse wheel, trackpad, touch). A keyboard workaround
  cannot prove mouse-wheel behavior — use the automation tool's real wheel/pointer API.

### Memory

Per `_shared/memory-flow.md`: retain recurring test-failure patterns and per-level
project traps (e.g. "config discovery is hard at smoke level in this project").
