# Conventions — Family-Wide Operational Rules

> This is the single source of truth for operational rules and definitions across the autopilot family. `DESIGN_PRINCIPLES.md` owns architectural design such as orchestrator, Skill, and agent separation; this document owns QA definitions, portable model roles, artifact conventions, and family-wide flags.
>
> Runtime adapter bootstraps list this file as a source of truth. The main agent reads it when QA, model-role, artifact, or family-wide flag work needs the definitions.

> `tools/build-manifest.py --check` and adapter `sync-native-* --check` verify manifests and projections; `tools/check-adaptation-boundary.sh` verifies adapter boundaries; `tools/skill-conformance/check.sh` verifies quantitative Skill rules; and `harness verify` checks installed surfaces. Human review owns semantic prose consistency.

---

## §1. Pipeline Intensity, Stage Graph, and Assurance (canonical)

The form and intensity below supply the default recipe; an explicit graph selects its stages. Rigor (§1.1) budgets only selected checks. QA policy output is a recommendation, never evidence that a check ran. There is no separate user-facing `--qa` selector.

| Stage | Meaning | Typical realization |
|---|---|---|
| `intake` | Parse request, mode, constraints, risk, and intensity | Route/capability preflight, spec significance, target selection |
| `orient` | Gather only the context needed for the selected intensity | Read spec, source, or material artifacts; `orient-lite` for quick |
| `plan` | Choose the work path before production | Absent for direct, inline micro-plan for quick and `solo`, durable plan for `team` |
| `plan-check` | Check that the plan can safely feed production | Included by the quick+ default recipe; optional in an explicit graph |
| `produce` | Create or modify the artifact | Code, draft, report, design, spec, or note |
| `verify` | Run a concrete checker | Tests, visual harness, claim verification, compile, consistency, or drift check |
| `synth` | Merge independent perspectives into one path | Only when perspective workers ran |
| `report` | Return outcome, evidence, artifact paths, and remaining risk | Summary, handoff, or user-facing report |

A route says four things: what the work is (its field and kind), who makes it (its **form**), how many layers of independent verification it gets (its **intensity**), and how deep a judgment each worker brings (its **model role**, §2.2). The size of the work picks the form; its risk picks the intensity; each worker's place picks its model role. They are chosen and recorded separately.

| Form | Who makes it | Chosen when | Dispatch |
|---|---|---|---|
| `direct` | The current session, inline | One reversible local completion unit (`WORKFLOW §0.2.1`) | Dispatch depth 0 only |
| `unit` | One unit alone, with no owner | One read-only job: a review, a lookup, a check | One depth-1 leg (`OPERATIONS §5.10c`) |
| `solo` | One registered owner that runs the kind's whole procedure itself | The work fits one session | One depth-1 owner; from `standard`, plus the kind's declared verification nodes at depth 2 |
| `team` | An owner and stage workers | The work does not fit one session: separable durable stages, several modules or adapters, a migration, or a direction that can still bend | A depth-1 conductor; the stages the kind's graph declares, at depth 2 (a kind may declare one stage, or none beyond its owner) |

Whether a route has an intensity marks the line between the forms: a route with none does one job and nothing checks it (`unit`); a route with one answers for the whole work (`direct`, `solo`, `team`). Records and commands keep their values: `selection.shape` is `direct`, `solo`, `staged` (the `team` form) or `framed` (a route whose form a frame leg proposes; not a form), a unit route's kind is `unit` and its records keep `quick` as a compatibility value, and `--shape staged` is accepted as `--shape team` (a frame proposal's `shape: staged` too). No sealed route is rewritten.

The intensity names a default **verification level**; the legs a route really opens are what its kind and chosen graph declare (`capabilities/topologies.json`), and the sealed route lists them.

| Intensity | Default verification level | Legs the graph actually opens | Rigor (§1.1) |
|---|---|---|---|
| `direct` | None; used only by the `direct` form | None | none/light |
| `quick` | None beyond the maker's own check | None | quick |
| `standard` | One independent review | The graph's review nodes, each at its declared width (e.g. code `solo`: one) | standard |
| `strong` | Two independent layers from different perspectives | The groups the kind and graph declare, two-way by default (code `team`: plan, plan-check, impl-review; `analyze-project` code: none; a narrowed code graph keeps only its retained anchors); a `solo` route adds an independent test after its review legs, where the kind declares one | standard |
| `thorough` | Strong plus a deeper check | A third leg (implementation-risk, simplicity, failure-mode or contrarian) only in a group that declares one; other groups stay two-way | thorough |
| `adversarial` | Thorough plus an adversarial pass | A separate adversarial pass only where the graph declares or selects one (code: the thorough nodes with `qa: adversarial`; `autopilot-ship`: a third security-review leg) | adversarial |

| Form \ intensity | `direct` | `quick` | `standard` | `strong` and above |
|---|---|---|---|---|
| `direct` | inline | — | — | — |
| `unit` (no intensity) | — | — | — | — |
| `solo` | — | the solo procedure, self-checked | the solo procedure plus one independent review, where the kind declares one (`one_shot_review` in `capabilities/topologies.json`) | the review legs of that declaration, then an independent test, where the kind declares one |
| `team` | — | — | the chosen graph's review nodes, each at its declared width | the groups the chosen graph declares |

| Cell | Stage graph | Plan and check policy | Dispatch | Assurance |
|---|---|---|---|---|
| `direct·direct` | `intake → produce → sanity/report` | No plan, plan check, or durable plan; final sanity only | Inline | none/light |
| `solo·quick` | `intake → orient-lite → micro-plan → plan-check-lite → produce → verify-lite → report` | One dispatch-depth-1 session; 3–4 focused plan questions and one concrete sanity check | Solo owner; no dispatch depth 2 | quick |
| `solo·standard` | The `solo·quick` graph, then `independent review → (blocking findings) one batched correction by the same session → closure check` | The maker's own plan check and verification stay those of `solo·quick`; the review is the tier's one selected pass | The owner starts the kind's declared review node at dispatch depth 2 with the command its task gives, and cannot close it itself; no conductor | standard |
| `solo·strong` and above | The `solo·quick` graph, then the kind's review legs, then `independent test`; blocking findings get one batched correction (two at `thorough` and `adversarial`) and the reviews and the test run again | No plan or plan-check group; the review legs are the implementation-review group the `team` route realizes, two-way at `strong` and three-way at `thorough` and above | The owner starts each group and the test with the command its task or receipt prints, and cannot close any of them itself; no conductor | standard at `strong`; thorough and adversarial at those intensities |
| `team·standard` | Chosen graph's nodes (list: `capability-route.py stages --capability <cap>`; chosen nodes, depth, width: `compose --explain`). Code `--shape team`: `plan → plan-check → execute → impl-review → test → report`, no frame; frame runs only sealed legs: `--graph` naming one: one (`deep`); both, a preset or a kind's promotion: two (`top`) | As the chosen nodes declare | Per node's owner and depth (ship `package`, refine `transaction`: depth 1); file-only handoff | standard |
| `team·strong` | Standard plus the groups the kind and graph declare on every retained graph anchor, two-way by default, and an optional fix loop (none where the kind declares no group, as in `analyze-project` code) | Open the declared plan-committal, implementation-review, or other risk groups, including in `--graph` subgraphs; a registry `width_by_intensity` may widen a high-value group to three legs | Stage dispatch plus bounded parallel-group fan-out/fan-in; exact width is route-sealed | standard |
| `team·thorough` | Strong groups plus the deeper legs a group declares | A declared group may add a third implementation-risk, failure-mode, or contrarian leg; unchanged groups remain width two | The base recipe realizes only registry-declared 2–4-way siblings; composed routes may add other bounded dispatch-depth-2 perspectives | thorough |
| `team·adversarial` | Thorough plus an adversarial failure-mode/security leg where the graph declares or selects one | Use the route-declared width and adversarial perspective; no undeclared fan-out (a graph that declares none keeps the thorough nodes) | Bounded declared group or composed adversary/verifier; dispatch depth remains at most 2 | adversarial |

Intensity controls procedure and default rigor; the recorded request, released decisions, approved endpoint, and node scope control delivery. Quick examples and concise procedures do not replace requested investigation, deliverables, or verification. Complete feasible assigned work, honor report endpoints, and report unfinished duties with the existing outcome semantics. A bounded stage stops at its assigned portion. A stage that produces the work is judged by the checks its own environment can run; the leg's wider verification belongs to the later verification stage and the owner, and a check the producing environment cannot run is recorded as a `handed-over:` line (exact command and reason) for them rather than as an unfinished duty; a check that ran and failed stays a FAIL.

Stage gates check whether output can feed the next stage. Independent QA runs only where selected, using a separate execution with a different declared persona or perspective. Same-harness review is independent (allocation order in §2.1). Further legs retain declared profile and perspective diversity. Final verification remains capability-specific. Never add an omitted plan-check or report an unexecuted check as passed.

Dispatch depth is a node's place inside one route, not process ancestry, runtime-native
agent nesting, or proof of registry membership. Dispatch depth 0 covers all
interactive sessions, including peers and steward sessions; dispatch depth 1 owns
the capability pipeline; dispatch depth 2
serves bounded review, perspective, and pipeline-stage nodes. Direct stays inline
at dispatch depth 0. A `solo` route's owner is one registered-headless session at dispatch depth 1 that runs its kind's whole procedure itself. At `quick` it opens no child node. At `standard` or higher (where the kind declares a one-shot review) it keeps that one owner, which makes the work itself; its children are the route's declared verification nodes at dispatch depth 2 (one review at `standard`; from `strong` the kind's review legs, the same declared group a `team` route realizes, and then its test). The owner starts them with the command its task gives (one command starts the whole group) and cannot close any of them itself. Its transport/schema
compatibility identity remains `worker_type=owner`, `unit=_kernel/owner`,
`owner_model_profile`, node `one-shot`, and topology `one-shot-owner`; those names do not make it a
`team` conductor. A `team` route's fallback attempts retain their node's dispatch depth when the
execution surface changes from registered headless to inline, or to a runtime-native subagent where the
route sealed a candidate for that hop (compose's readiness check records none). No route has a node at dispatch
depth 3 or greater; a unit route a worker opens is a route of its own: its leg is dispatch depth 1, hangs below
the caller in Fleet, counts under the worker governor's caps and widens nothing of the caller's scope (`OPERATIONS §5.10c`).
Resource runners and Claude agent-team teammate sessions are separate lifecycle
surfaces and carry no dispatch depth.

Conditional capability follow-ups are owner postconditions, not dispatch
nodes. `capabilities/topologies.json` declares their activation condition,
terminal anchors, and source-output references; the route compiler seals the
effective direct, `solo` (quick), or `team` anchors. A false readiness predicate
produces its declared typed skip and does not add dispatch depth or invalidate
the primary artifact. For the note follow-up, only a bounded live remote-DB
probe activates the postcondition; hooks and environment-variable presence
alone are insufficient.

### §1.1. Verification Rigor Tiers

Rigor budgets assurance inside the selected graph. It creates no stages or dispatch depth. Reviewer counts bound a selected pass; they do not require fan-out after each stage.

| Rigor | Derived from | Plan check | Selected independent pass | Final verification | Retry budget |
|---|---|---|---|---|---|
| `quick` | `quick` | Self-check or 3–4 focused questions | None by default; the self-check itself carries the adversarial stance below | One concrete sanity check | None automatically |
| `light`/none | `direct` | Focused self-check if present, held to the adversarial stance below | At most one fast reviewer at an already selected review point | Focused command, render, or source check | One pass |
| `standard` | `standard`, `strong` | Lightweight independent review where planning exists | Frame is a fixed two-leg depth-0 bootstrap that does not scale with rigor; `strong` opens every declared strong-tier plan/implementation-review group and may widen selected high-value anchors according to the sealed registry policy | Normal capability verification; source check when relevant | At most one correction |
| `thorough` | `thorough` | Deeper or multi-axis review | Keep declared groups and realize their thorough width, commonly adding an implementation-risk, failure-mode, or contrarian third leg | Broader evidence and adequacy review | Up to two corrections |
| `adversarial` | `adversarial` | Hostile owner-plan critique | Realize the adversarial route width and any selected security, contradiction, or failure-mode perspective | Verification plus adversarial evidence | Two corrections plus one selected adversary pass |

A correction in the retry budget is one **batched** pass that closes every blocking finding of the failing round together; the review that follows is a closure check of that list plus the delta (unit Round Protocol), never a fresh full audit. The closure check is placed first on the harness of the review it closes (that attempt's row names it), as a new session there that gets the prior review and delta as text; a sealed `--pin worker=` and the unsandboxed placement of handed-over checks still lead, and a harness that is limited, disabled, past the usage gate, outside the node's policy, in a lower band than a usable one, or outside the quality peers of a review under a known owner leaves the usual order. The round kind follows the node's lineage, not the content subject: a correction changes the reviewed content, and while the lineage's latest substantive verdict is blocking the next admitted review is that closure check on the corrected subject. The budget unit is the **verdict round** — a round that renders an actual judgment (a recognized success note, a blocking review, or an explicit FAIL), not a crashed, capacity-dead, or invalid-envelope attempt that never reached one; the cap counts only verdict rounds, so a verdict-less round neither spends it nor creates findings to close. For a review leg with a known content subject the tier's correction budget is the corrections admitted unconditionally; beyond it a closure check of corrected content is admitted while the latest check shows progress (review convergence, below), so a converging correction is not refused by count and a stalled one is not rerun as the same full review. If the lineage has no substantive verdict yet, the next admitted review makes an independent first judgment of the current subject using applicable existing evidence, even when the node has earlier verdict-less attempts in its lineage; if its latest verdict passed and the content changed, it is a delta check of the change and what it affects, not a fresh audit. A run of verdict-less rounds that actually crossed the launch fence is bounded on its own axis: after `B=2` consecutive verdict-less rounds on the same node, the node is `verdictless-bound` and routes through the sealed fallback chain's remaining unregistered hop (native subagent, then owner-inline) instead of a third silent registered attempt — a live gap in launched verdicts is a stall, not a budget the node can keep spending against. Terminal rows with the strict no-start proof stay outside this streak; an open registration still reserves its round. Their bound is the sealed fallback chain itself: one start moves past every candidate that does not start, and a group gap is placed again without the harnesses it could not start on until none remain (`parallel-headless-unavailable`). A review round that ends with blocking findings is a completed round, not a failed worker (`completed-review-blocking`); when the verdict-round budget is spent (for a review leg with a content subject: when its convergence ends) and the last round still reports blocking findings, the owner closes the gate itself with an owner-closure record (`round_{N}.owner-closure.md`) that names every blocking round and its disposition, and `OPERATIONS §5.10` owns the evidence contract that lets that record complete the node.

A settled, still-open blocking review bound to unchanged input is returned on the same start without another round; correct the findings together and rerun that start for the closure check. A changed subject follows the existing revision and budget rules. A settled `BLOCKED` execute handoff is not continued from its wording: the same start launches nothing and prints the next step (raise to the parent if it needs the person; otherwise rerun the same start with `--prompt-file <file>` holding the remaining items) within its existing budget. Preserve the original FAIL and prior partial work.

For implementation reviews, the runtime observes the source-content subject automatically. The subject decides currency and the same-content refusal, not a budget: reposting the same content, changing only reports or marker sequence, or returning to earlier content does not create a new round, and a different source subject does not mint a fresh verdict budget; review convergence decides whether it is checked. The round kind still follows the lineage (above): after a blocking verdict, the corrected subject gets the closure check of that 🔴 list and the delta, not a fresh audit. A PASS remains bound to the subject recorded at launch and cannot satisfy a changed subject. A legacy PASS without a source binding remains unknown and is not assigned a subject from `launch_head`; if continuation reaches that marker, it resumes at the review for an ordinary independent judgment. The round number and verdict history remain node-lineage history. Owner-closure is available only for an eligible blocking review and cannot convert PASS into a new completion. A review the ship deploy node depends on is counted the same way once a parent deploy request exists: its subject is that request's hashed inputs inside the review's own input scope, so changed deploy inputs get one ordinary independent review and identical inputs stay capped.

The same content-budget meaning applies when the existing resolver can identify a review's artifact or document input. Plan/spec reviews use the exact selected input bytes and additional sealed files the review consumes; producer, path, and marker changes are excluded from the content budget. Design verification and critique share the sealed build payload and resolvable design-contract input, excluding review and handoff outputs. Other capped reviews use only exact files selected by their sealed input paths and producer scopes; a bare logical input name is concrete when an upstream producer declares it as a directory output (`experiment-scaffold` from `experiment-scaffold/**`), so corrected scaffold or config bytes are a new subject. Unresolved symbols and resource outputs keep their existing identity. A newly resolved logical-directory review gets a content subject only when all non-resource bare inputs resolve; a partial payload keeps the whole review on its legacy identity. Unbound legacy markers retain their upstream-completion currency and completed GPU reuse, without rebinding old PASS bytes to current inputs. When unchanged content has spent its budget on PASS verdicts, the refusal names the next step (`use-current-pass`: continue with the successor's start) instead of an unresolved-verification report; changed content is admitted without any registry or marker edit. These subject families remain separate from source and deploy histories. A return from A through B to A reuses A's spent verdict budget but advances currentness, so an earlier PASS does not become current again. The verdict-less bound follows the node lineage across content changes; only a substantive verdict or the existing strict progress rule resets it.

**Review convergence.** A review leg with a content subject (plan, document, design and implementation reviews; not `test`, and not a pre-deploy ship review, which keep the counts above) is judged by what its findings did. Keep JSON, YAML and other structured results in their declared format. A blocking verdict alone gives a new revision path only to a single, explicitly named Markdown report (`.md`), so later stages can still read structured results at the declared path. Before a new review can overwrite a JSON or YAML verdict, retain the last blocking report beside its attempt binding. Hand off only a copy matching the recorded digest and flag unavailable evidence. This copy does not authorize downstream completion. Each Markdown review report ends with one `review-ledger` block (`roles/worker-types/review.md`, carried to every review worker). It records each prior 🔴 the assignment lists as `closed`, `open` or `regressed`, and each finding with its two words `when` and `then`, what was `seen` that makes it `usual`, the `blocking` the words decide and `origin` (`first`, `delta`, `late`). The runtime qualifies finding ids by attempt and hands the open and earlier-closed ids to the next round. An episode is the run of blocking verdicts since the lineage's last PASS (or owner-disposed list). A check progresses when it closes at least one prior 🔴 and none of these holds: a finding closed earlier came back (`alternation`), a finding stayed open through two corrections (`repeat`), corrections opened new blockers in a second check of the episode (`expansion`), nothing closed (`no-progress`), or no readable ledger (`unproven`). Within the tier's unconditional corrections, and afterwards while the latest check progresses, a closure check of corrected content is admitted. A stall keeps the evidence (ids, attempts, class) and asks the owner to re-examine cause, design or scope, or hand the correction to another owner, instead of patching again; corrected content then gets one last independent check. When that check blocks too, or a finding comes back twice, the list's corrections end: the same start says so already on the judged content, a team owner uses the existing owner-closure, and a `solo` owner reports the remaining findings with `verdict: FAIL`. On a `solo` route a correction the parent session sends after that end, once it has restarted the owner and the content has changed, opens one new episode whose list is the remaining findings and whose next check is a closure check of them and the change; the owner cannot open one itself. In progress an open finding survives one more check and an episode admits new blockers in one check only, so the checks are bounded by the findings themselves. What may block does not depend on the reviewing model: the reviewer gives each finding two words, `when` it happens (`usual`, `rare`, `made`) and what happens `then` (`lost`, `wrong`, `slow`, `look`, `rule`), and only a reproducible `usual` with `lost` or `wrong`, or `rare` with `lost`, is a 🔴. A `usual` names its ground in `seen` (a real record and its count, the task's own words, or the first plain use); without one the finding is `made`. Everything else is a 🟡 note, most important first, and does not block; Scope and Done speak of ordinary use, so a `made` case does not break them. `roles/units/_shared/stance.md` owns what the words mean. A recheck closes a prior blocker only once the case it wrote works, and holds a narrower case left over, what the change brought in and `late` findings to the same bar. The runtime counts repeated, late, regressed findings and blocks after a PASS on unchanged material (reversals) from the ledgers and shows them in the next assignment and the owner's notice; progress is read from the same failure, not from counts alone. History without ledgers reads as `unproven`, so it gets the one last check and then the existing path.

An unavailable check remains **unverified (reason)**, including when the user accepts that limit. It contributes no test PASS. Required unknowns still produce BLOCKED; an accepted verification limit is carried into the normal completion report rather than redispatched indefinitely. With no substantive verdict to overturn, use the existing unregistered completion hop, not the FAIL-only owner-closure record. The common writer binds that completion to its current review inputs for source, document, design and artifact reviews alike, preserving native-review independence or owner-inline degradation. Live or unsettled work keeps its existing settlement barrier; a real FAIL retains its findings and disposition.

Verification evidence remains usable across stages, people, folders, and interruptions while its source, target and scope, relevant inputs and dependencies, and execution conditions match. Current verdicts assess that evidence, changed behavior, known failures, and required unknowns. New local checks address unresolved defects or missing or invalidated evidence; broad reruns need a concrete uncovered broad impact. Before another check, rerun, or review round, name the open risk or decision its result could change; when there is none, stop checking and advance — a stop rule, not a pass: what the evidence cannot confirm stays unproven (`roles/units/_shared/stance.md`). Reviewer counts and round budgets are ceilings, not work quotas. Once the requested outcome has sufficient evidence and no required blocker remains, advance to the authorized handoff or closure. Cosmetic findings stay advisory.

Two properties cut across every rigor tier and do not scale away at low intensity:

1. **Adversarial stance is universal (all tiers, including `direct` and `quick`).** Any review or self-check that runs adopts a refute-by-default posture: it actively tries to falsify the artifact's correctness claims, enumerates the concrete failure modes it can substantiate, and treats inadequate evidence as *not proven* rather than a pass. This is a stance inside whatever check already runs, not an added stage, so it adds no dispatch at `direct`/`quick`. It is what makes review adversarial before any separate adversary *pass* exists.
 2. **Independent exploration is bounded and uses distinct personas.** Registry-v6 `parallel_groups` declare exactly which direction, plan, review, or verification anchors fan out, their intensity-specific width, and ordered execution-profile/perspective legs. Width is 2–4 and is never inferred from reviewer count. Distinct `perspective` values and separate blind executions provide independence. Independent review needs another model, not another harness. Automatically allocated frame pairs and width-two groups other than review groups prefer a different harness only as a tie-break among candidates above the usage gate in the same quality band; width-two review groups take a different harness only to break a tie the usage share leaves. The same harness is used when no such ungated alternative exists (a gated harness is not chosen for diversity), the usage share of a review group prefers it, or an explicit frame/worker pin selects it, with that reason recorded. If an applicable width-two pair lands on one harness and resolves to the same concrete model, or a review leg would run the model its producer last ran (its producing predecessor, or the `one-shot` owner of a `solo` route), shared model-profile code may rotate the selected leg to the next declared profile whose configured model differs. Explicit `--profile`, `--explicit-profiles`, and harness/profile-only pins remain eligible for rotation; only a concrete model pin or capacity-retry-chosen model is preserved. Traversal skips profiles configured to the sibling's or producer's model and skips `top` and `mini`; profile order is a decision rule, not a quality ranking. A leg sealed at `top`, the person's choice, keeps that tier against its producer's model and records `model_diversity=same-model-selected`; only a same-harness pair on one model turns a `top` leg, as before. Models are compared without their provider prefix, so one model that OpenCode serves under both of its providers counts once. Unavailable or limited alternatives keep the sealed profile and record why. A review leg's turn goes one model down at most, to the first lower profile whose model differs from the sealed one (Claude `deep` from opus to sonnet, not on to haiku); when both legs of a pair sit on the producer's model and that one step is free for one leg only, only that leg turns. A single review leg follows the same rule after usage, the gate, the band and any pin order its harnesses: on its producer's model it turns one model down on that harness, else the next harness the same gate and band admit takes it, else it runs the sealed model; this is not a refusal, and a pinned review harness keeps its place. A code review started on its own (`--unit qa/code-review`) has as its producer the owner that last worked in its worktree or, started from the repository's own folder, in the one worktree with a registered owner whose absolute path its sealed task text holds; it makes the same one-model turn on the harness it was placed on, else runs the sealed model, and with no such owner, or more than one such worktree, it runs as sealed. The launcher decides each review leg itself from the shared plan and the usage it sees, so a first start, a resumed start and a rerun decide alike; a selector's or batch's hint is only compared with that plan. A capacity retry's cascade passes over the producer's model when it holds another, and a turned review that dies on capacity with nothing left in the cascade goes back once to its sealed model. The receipt then compares the model that runs with the producer's, whatever path led there: on the same model it records `same-model` (the launcher looked and no other model was usable), `same-model-selected` (the person's tier or model) or `same-model-unchecked` (it ran so without that search), and the completion summary repeats it. Width-three-and-wider groups keep their current rules. Historical routes with same-harness, different-persona completions remain valid. For the code track, the frame pair is the depth-0 bootstrap layer (two legs by default and at `standard+`; explicit `quick`/`direct` narrows to one only without protected paths, multiple adapter paths, or spec/ship hints), not a group; plan and implementation review start at width two for `strong` and add a light implementation-risk or deep failure-mode leg at `thorough+` (a `solo` route borrows the implementation-review group for its review legs, with the same widths and the same legs, and no plan or plan-check group). Below `strong` the default stays one review lane with a light plan review (decision 2026-11-03: more default legs add dispatch cost, the 2026-11-02 direction is to make rounds converge rather than add more, and Codex was then out of new dispatch for its weekly quota). Other capabilities keep their migrated width-two groups unless their own registry/spec explicitly widens them. All legs are blind siblings at dispatch depth 2, write disjoint artifacts, and join before continuation; evidence synthesis is not a majority vote. `direct`/`quick` stay single-session but keep the adversarial stance from (1).

 3. **Leg class is a gate-authority axis, separate from the model-profile budget axis.** Every leg declares `leg_class: peer` or `leg_class: auxiliary`. A **peer** leg carries part of the group's gate authority — at least one realized peer leg must land on a quality-peer harness (SD-100 ①; when the user's policy defines no quality-peer harness at all — an OpenCode-only setup, disjoint deep bands — the group is not refused: it proceeds and records `sole-gate-non-peer-harness`, while a defined quality peer that is merely unavailable still refuses) — and retains a distinct declared persona in its own execution context. An **auxiliary** leg is advisory: it widens the group with a closed narrow check (assumption, edge-case, failure-mode, simplicity, test-gap) on the `light` budget, cannot block the stage by itself (its unit verdict enum carries no blocking token), and its findings feed the arbiter's `auxiliary_findings_considered`. The **arbiter is never the group's own anchor** — it is the owner's merge record for a `review-worker` anchor, the declared downstream consumer for a `map-worker` anchor, and the direct downstream `review-worker` for a `pipeline-stage` anchor (`OPERATIONS §5.10`). `model_profile` remains the execution-budget axis and never selects gate authority; a peer leg's budget and an auxiliary leg's advisory role are orthogonal. Existing `light` scout legs on `frame`/`plan`/`impl-review` stay `peer` — only newly declared narrow-check legs are `auxiliary`.

Track rules:

- Code has no fact-checker; ground truth is code, tests, runtime behavior, API/CLI surface, and selected security review.
- Document, research, refinement, and note tracks fact-check only when claims, citations, cards, or external truth are in scope.
- Design, apply, and ship require executable render, build, compile, or deployment evidence; reviewer prose never substitutes for it.
- Spec review checks coherence and downstream API/data/UI impact; factual citations may additionally require source checking.

Form resolves in this order: explicit `--shape` or `--unit`, a frame proposal's size and shape, then the framed route. Intensity resolves in this order: explicit `--intensity`, capability default, then request shape in `WORKFLOW §1.1`. Rigor then maps deterministically: direct to none/light, quick to quick, standard or strong to standard, thorough to thorough, and adversarial to adversarial.

Form and intensity are separate, but not every pair exists. Allowed pairs: `direct` with `direct`; `solo` with `quick`, or with any intensity from `standard` up where the kind declares a one-shot review (`one_shot_review` in `capabilities/topologies.json`; code does); `team` with `standard` or higher. With an explicit form, an omitted intensity takes the form's default (`SHAPE_INTENSITY`): `direct` for `direct`, `quick` for `solo`, `standard` for `team`; the pair is then checked like a typed one, and a kind that cannot carry it is refused with the allowed values. `standard` does not imply `team`: work that fits one session stays `solo` where its kind declares a one-shot review, and `team` is chosen for the size of the work, not to obtain a review that `solo` could give. A unit route (`--unit`) has no intensity: it is one unit's one job, `--intensity` is refused for it (an old `--intensity quick` is accepted and ignored), to have the work checked open `solo` or `team`, to judge more deeply raise `--profile`, and its records keep `quick` as a compatibility value. Depth of judgment is not intensity either: to have work checked more deeply, raise the intensity, since each layer brings an independent verifier at its own model role, rather than the maker's model. A promotion signal raises the intensity, not the form: `--shape solo` with a signal is `solo` at `standard` (or the higher intensity asked for) where the kind declares that review, and otherwise stays the team route it sealed before. A frame proposal whose known intensity its shape does not allow keeps the highest allowed intensity at or below the proposed one, and when none is allowed takes the form's default (a `team` proposed at `quick` becomes `team` at `standard`, which is higher than proposed); the change is recorded for review, and unknown values remain invalid. A person-entered CLI mismatch is refused with the allowed values.

An external adversary is required only when an adversarial graph actually selects that pass. The adapter must prove that a different reviewer, engine, or harness ran. If an explicitly requested adversarial pass is unavailable, fail loudly; if routing auto-escalated, fall back to thorough and report it. Runtime wrapper names are not portable semantics.

`--no-fact-check` and `--no-style-audit` remain orthogonal and appear only on capabilities that expose those checks. `code-plan` realizes durable plan and plan-check for `team` routes; `solo` and `quick` keep an inline micro-plan. `code-refine` corrects an existing durable plan and is not automatic in quick. `code-test` scales concrete verification with rigor. `code-report` reports and synthesizes without adding QA.

### §1.2. Token and Context Pressure

The portable invariant is **token pressure ⊥ intensity**. Pressure is an observed response-shaping signal, not a pipeline selector or assurance budget. It may shorten user-facing explanation and defer unrequested optional extras, but never changes graph, depth, dispatch, model role/profile, effort, plan check, parallel-group width, reviewer budget, verification, retry contract, or definition of done.

Portable telemetry distinguishes active context, cumulative session counters, and a response-policy score. Never reuse a generic adapter field with different runtime meaning. Unknown, stale, malformed, unsupported, or decreasing counters fail open to the selected pipeline and report degraded availability. Forks and subagents have separate denominators.

Context belongs to the exact native session or registered attempt observed. A
parent, neighboring worker, shared directory, or recent transcript cannot supply
another session's numerator or denominator. Keep requested configuration, native
effective window, cumulative usage and an observed applied compaction trigger
separate. Display may use that session's native measurements when its applied
policy is unknown; missing measurements remain unknown, including a missing
owner when only workers were observed.

The display's latest server-reported usage and percentage remain distinct from
native compaction pressure: an exact-session, compaction-interval and usage-time
observation of the native estimate, applied limit, scope and timestamp. Supported
native telemetry takes precedence over bounded reads of existing internal logs.
Unavailable, changed, mismatched or stale diagnostic evidence means unknown,
including any remaining headroom. This display observation uses existing refresh
paths and grants no input authority or additional model instructions. The fixed
500K/700K work-preservation notices describe saving work, not guaranteed time
before native compaction, and reuse the same pressure without changing idle policy.

Pressure cannot reduce validation, tests, error and data-loss handling, security, auth, permissions, accessibility, spec and plan gates, sandbox and approval, git/write/hook/liveness guards, required tools, or input context. Automatic pruning stays off. An adapter may inject a compact output directive only on a verified pressure-band transition; normal, unknown, unsupported, native-owned, and repeated bands inject zero bytes. Runtime-owned budget config is read-only unless the user explicitly chooses a separately verified native opt-in.

## §2. Portable Model Roles

Shared contracts use model roles rather than concrete model names. Vendor-specific models are adapter implementation values.

| Role | Meaning | Typical use |
|---|---|---|
| `fast reviewer` | Low-cost, low-latency broad review with known ground truth or surface-heavy checks | quick/light QA, style, coverage, cross-reference, verbatim matching |
| `deep reviewer` | High-reasoning domain and methodology judgment | methodology, safety/security, architecture risk, standard+ quality review |
| `fast fact-checker` | Narrow comparison of claims against source artifacts with limited creativity | citation, venue, year, metric, lineage, table values |
| `fast writer` | Low-cost assembly of verified artifacts into a user-facing summary | Short mechanical synthesis |
| `deep editor` | Reader-facing prose written for a person to read | Final reports, polish, translation |
| `deep maker` | Generation requiring aesthetic, strategic, architectural, or domain judgment | Planning, research synthesis, visual design, editorial rewrite |
| `deep orchestrator` | High-judgment conductor for stage gates, failover, and evidence synthesis | `team` dispatch-depth-1 capability owner |
| `external adversary` | Hostile review through an independent engine or runtime | Adversarial verification |
| `orchestrator` | Balanced mechanical coordination of already decided calls, paths, and states | Wrappers, dispatch mechanics, report assembly |

### §2.1. Dispatch Routing

The default role for a `team` conductor is `deep orchestrator`. Do not alias the retained balanced `orchestrator` to it. A role names behavior and responsibility, not execution budget. Dispatch selection order is explicit route profile and target (including an explicit route pin: `compose --pin <owner|frame|worker|review>=<harness>[:<model>[@<effort>]]` seals a tool and optionally a model and effort once, and every launch, resume and replacement of that route reads it; pin a top model only when the person names it or asks for `:top`; the route's parent session may later move an owner, frame, worker or review pin with `start --route <file> --pin <target>=<harness>[:<model>[@<effort>]]`, which leaves the sealed route as it is, records the change beside it with the launch tuples the runtime probed for that pin and what the runtime knew of the instruction's source, and applies from that target's next launch; an attempt that already launched keeps what it launched with). The worker pin applies to every stage, including reviews without their own pin. A review pin takes precedence on review-worker legs and review units. An owner pin selects only the owner and does not pin frame legs; every launch, resume and replacement reads the pin of its own target. A depth-1 frame leg is eligible on any harness the route's evidence admits for its owner or for its own launch (`route_authority.depth1_supported_harnesses`), and its first selection follows the owner's rule. After usage gates and quality bands, automatically allocated frame pairs and width-two groups other than review groups prefer a different harness only as a tie-break among ungated candidates of the same band, and width-two review groups only after the usage share; an explicit frame/worker pin, a review group's usage share or the absence of such an alternative selects the same harness, with the reason recorded. If such a width-two pair resolves to one concrete model, or a review leg to its producer's model, shared code may rotate the selected leg to the next declared profile whose configured model differs and passes the existing target-usage check. Explicit `--profile`, `--explicit-profiles`, and harness/profile-only pins remain eligible for rotation; only a concrete model pin or capacity-retry-chosen model is preserved. Traversal skips profiles configured to the sibling's or producer's model and skips `top` and `mini`, and a `top` leg keeps its tier against its producer's model; profile order is a decision rule, not a quality ranking. The sealed profile remains in route evidence, and no eligible alternative records its reason while running under the seal. Then apply persona independence, in-class stage affinity, allocation ordering, cost, and latency. Portable core records role, model profile, and any required harness-family axis separately. Adapters own exact model IDs, effort/variant realization, runtime probes, and eligibility.

A profile with no model is unavailable for new launches on that harness. Fleet MODELS
can clear OpenCode top, deep and balanced-deep with the existing model-setting command
and displays the result as `— not set`. Automatic placement omits the harness for that
profile. An explicit request for the cleared profile reports that it has no model.

Harness capacity is evaluated only inside user-declared quality bands. A fresh
headroom signal may reorder quality peers and may promote a declared relief band
below that profile's threshold; it never makes a lower-quality harness a default
peer or lowers the sealed model profile, except for the verified same-harness width-two model-diversity choice described below. Missing gauges stay `unknown` and recent
exact attempts are only a deterministic tie-breaker. A main agent should explicitly
choose an allowed relief harness for low-risk, independently verifiable work when
the weaker output cannot silently become final; it records that semantic judgment
instead of encoding a permanent vendor-capacity claim in
portable core. User-local policy owns enabled harnesses, band membership, and
promotion thresholds; installation creates it once, connecting the runtimes that are
installed and signed in (with none confirmed, those installed), and
subsequent updates preserve it.

The bands are a recommended default, not a wall. A policy that breaks one
(OpenCode in a deep band, an empty or disjoint
quality-peer pair, an OpenCode-only setup) is still read as written: the validator
prints `warning=` lines, readers use the normalized policy, and only structural
damage rejects the file. `hearting connect <name>` and `hearting disconnect <name>`
change the enabled list; a disconnected harness keeps its rows, which readers skip
without a warning until it is connected again. A harness left out of a profile means "skip it for
this profile" (the shipped `deep` omits OpenCode). Every enabled harness is a
worker candidate; the optional `allocation.harness_weights` block scales a harness's
target share of default placements in the `balanced` strategy (the shipped default
gives the slower OpenCode `0.3`) and does not override explicit selection, a pin or
hard eligibility. A field name inside that block (`design: {codex: 1.0}` or `docs: 1.0`) overrides that field's row of the registry's default `field_harness_weights` (core/OPERATIONS.md §5.10). A kind name inside `allocation.depth_affinity` (`debug: claude`, `supervise: none`) changes or drops that kind's default lean (`kind_harness_lean`, same section).

New routes using the `balanced` allocation strategy count registered `light`
attempts in their own rolling window. Light peers are sized by remaining
headroom, with equal base shares. Other profiles count the remaining attempts,
including older rows with no profile, and keep their configured harness, field,
and depth weights. Existing seals retain their shared window and weights.

`utilities/dispatch-route.sh` is read-only and emits stable key/value trace, rejected, fallback, and unknown records. It does not register, launch, or mutate caches or worktrees. Without an adapter probe, OpenCode remains `unknown` rather than guessed.

For a `team` route with a fixed owner harness, readiness checks that owner as
the conductor of its workers, even when a different harness composed the route
or its frame supplied the first evidence. Ordinary start fills missing checked
evidence through the existing pin journal, retaining the sealed route and intent.
A repeated pin may supply missing evidence without changing the choice.

### §2.2. Adapter Mapping

Every adapter maps portable roles and execution profiles to runtime models, tools, and prompt profiles as a quality-reproduction contract. A route-bound dispatch always carries both axes; wrappers do not infer the execution budget from role wording or silently inherit the interactive model; a model differs from the profile default only through a route-sealed pin (receipt `model_source=pin`, `model_pin_status=`), a checked capacity retry, the verified same-harness width-two pair rotation re-derived by shared code, or the repeat-failure escalation the same shared code re-derives from the registry (receipt `profile_escalated_from=`, `OPERATIONS §5.10`). Pair selection follows §1.1: its model comes from a declared adapter `models.conf` profile, with the sealed profile retained in route evidence. Update and read core before changing adapter maps or generated agents.

The portable execution profiles are selected by the independent
`judgment_requirement × execution_scope` demand resolver; profile names are not
a scalar quality ranking:

| Profile | Intent | Adapter budget | Registered topology |
|---|---|---|---|
| `deep` | Difficult or uncertain judgment | configured deep budget | allowed |
| `balanced-deep` | Important judgment requiring extra review headroom | configured important-judgment budget | allowed |
| `balanced` | Predetermined work with an extended multi-step execution | light model with high execution budget | allowed |
| `light` | Predetermined, short local execution | configured light budget | allowed |
| `mini` | Lifecycle, classification, title, or explicitly micro-semantic help | configured micro budget | forbidden for substantive registered dispatch-depth-1/2 owner, stage, and review nodes |
| `top` | Above deep: the harness's main-session-only model, only by a route-sealed explicit selection under important or difficult-uncertain judgment. An agent picks `top` only when the person said so | configured top budget, opt-in; an older OpenCode user file may omit it and use the installed default collapse without rewriting that file | (a) the route-sealed dispatch-depth-1 owner and the depth-1 frame anchor leg, and (b) at intensity `strong`, `thorough` or `adversarial`, a depth-2 stage worker or review/verification leg the person named with `--explicit-profiles` (key: the realized node id, `__owner__` for the owner; a fan-out `map-worker` leg and a step the owner runs itself are not eligible). Not a default, matrix cell, policy band, automatic promotion, pair-rotation target or capacity-cascade step, and not set route-wide (`--profile` has no `top`) |

Compile and compose use one pure resolver. `profile_demand`
contains `schema_version: 1`, `judgment_requirement`, `execution_scope`, nonempty
`judgment_reason` and `execution_reason`, and nonempty `evidence_refs`.
Predetermined work selects light for short-local execution and balanced for
extended-multistep execution. Important judgment selects balanced-deep at either
length; difficult-uncertain judgment selects deep at either length. Length alone
never selects a deep profile. Important explicit deep records additional judgment
headroom. These are recommendations: an explicit known profile takes precedence
without requiring a demand document or a justification for overriding the matrix.
For a parallel group, `--explicit-profiles` wins for the named node/leg only;
unnamed legs retain their declared profiles; a leg's realized id (for example `impl-review-alternative`) is its key. A `top` value on a depth-2 stage worker or review/verification leg is accepted only at `strong` or higher (give `--intensity`; the route does not infer `strong`) and only when the person named that node, and at most one leg of a parallel group may be `top` (the batch contract's `MAX_TOP_LEGS`); compose refuses a lower intensity, a fan-out `map-worker` leg and a step the owner runs itself with the cause named (a step the owner runs itself is reached through the owner's `__owner__` key). A route-wide worker pin's model still wins over a node's `top`, as it does for the owner. A stage or leg selected at `top` that runs below it (on a harness whose config resolves `top` to a lower tier, also in a same-harness pair, which rotates neither leg when one is `top`, or on the native-subagent or inline hop) keeps going, and the lines that already report it (the stage receipt, the degradation ledger, the batch leg, `workflow-supervisor status` and the route's completion summary) carry `tier_note=selected top, ran <harness tier | harness native-subagent | inline (owner harness tier)>`; an owner tier the registry did not record reads `tier unknown`. A review leg whose named tier turned one model down, off its producer's model or its paired review's, is named on that same line of the status and the completion summary (`selected deep, ran claude balanced`). An explicitly selected profile (`--profile`, `--explicit-profiles`, or a harness/profile-only pin) remains eligible for same-harness pair rotation; only a concrete model pin or capacity-retry-chosen model is preserved. Traversal skips profiles configured to the sibling's model and skips `top` and `mini`; profile order is a decision rule, not a quality ranking. Compose records omitted presets in
`omitted_parallel_presets` and displays active-intensity omissions before launch,
including `terminal-anchor`; this notice does not change the terminal/group contract.

The selection records schema/source/resolver_version/demand_digest/resolved_profile/
judgment_floor/reason. `judgment_floor` retains the historical field name for the recommendation,
not a launch minimum; it is unknown when no demand was supplied. Compile and compose seal the normalized demand and selection
for the owner and every realized node/leg; all launch surfaces consume that seal.
Unknown/partial inputs, empty evidence, version mismatch, or tampering fail before
spawn. Completely unannotated versioned stages keep their existing profile with
source=legacy, demand_digest=null, judgment_floor=unknown and
reason=unannotated-existing-stage. Existing sealed routes retain their original
bytes/hash. New ad-hoc stages provide either an explicit profile or demand inputs.

The unannotated defaults are: a quick owner whose result is itself the judgment or the researched/designed document (audit,
research, spec) and a resource-resume check keep `balanced-deep`; every other quick solo owner starts at
`balanced` when nothing shows the work is hard; a standard+ owner is `deep`. They are compatibility
defaults (a solo owner at `standard` or higher, which makes the work itself, defaults to the `balanced`
its recipe declares), used only when neither an explicit profile nor an owner demand is supplied. A complete owner demand
selects its model through the same resolver as a stage; intensity does not impose
a second profile floor. Compile and verification recompute this one selection,
and a `solo` owner's process carries its own selection. Registered-profile
eligibility, QA, intensity, depth, peer authority and vendor constraints remain
independent. Invalid supplied data or an unknown profile is rejected before
route issuance; choosing outside the recommendation is not a refusal.
`compose --profile light` selects light for the owner and model nodes; an
optional per-node explicit map overrides that choice without a demand file.
Capacity substitution stays inside the sealed profile and eligible vendor band.
Effort labels are adapter/model-relative operating points, never portable scores.
OpenCode balanced preserves the selected light point and reports
`collapsed-balanced-to-light`; explicit supported settings take precedence.

Mixed work crosses an explicit judgment boundary: a judgment node supplies the
chosen decision, evidence, approved execution scope and stop conditions. A following
predetermined node references that handoff. New important decisions, out-of-scope
choices or high uncertainty stop execution and require a newly sealed judgment
node/route. Only a handoff with no unresolved judgment permits returning to the
execution cell. Never mutate the existing sealed profile or waive QA on return.

### §2.3. Unit Catalog and Role Binding

Dispatchable behaviors live in the
portable **unit catalog** at `roles/units/<family>/<unit>.md`. A unit is the single
declaration of one dispatchable behavior atom; its frontmatter binds the portable role
name, worker type, floor, and I/O semantics (`roles/units/_schema.md` is the authoring
contract). `family` is a grouping label only — no runtime team agent exists on any
harness. The native agents Hearting ships (`light`, `balanced`, `deep`,
`general-purpose`) are the depth names of a native subagent call, which the pre-tool
hook starts as a `general/explore` unit route on Claude and Codex
(`core/OPERATIONS.md` §5.10c) only when that is certain: a person's session, the
definition the harness picks is Hearting's shipped one or a built-in, and nothing
else decides the call (`capabilities/unit.md`, A native subagent call). A user's own
definition of the name, another hook or permission rule, or a worker's call runs
natively.

`general-purpose` defaults to `balanced` in every adapter's catalog. A registered
unit route started by an unnamed Claude call selects `balanced`. A `Plan` route
selects `balanced-deep`. Claude's native model hook injects the configured tier
model for unnamed calls and honors eligible model pins on named definitions.

Role binding rules:

- Every topology node references a catalog unit; the node's `role` must equal the unit's
  `role` frontmatter. The topology separately declares `model_profile`, and concrete
  models resolve per adapter through `models.conf` — a unit never names a model or profile.
- Independent review (including the hostile external-adversary pass) dispatches
  the relevant review persona into a separate execution through the standard
  transport. The same harness is sufficient; there is no separate wrapper-team agent.

For `team` code stage dispatch, role and profile are explicit and route-sealed: the two frame legs run `top` (a pin or explicit profile wins; this is the frame's own default, apart from the plan node's), ordinary plan uses `deep maker + balanced-deep`, execute runs its `dev/backend` unit at `balanced`, plan check, implementation review and test run at `light`, report (the reader-facing final artifact) uses `deep editor` with `balanced-deep` as a recommended default that `--profile`, `--explicit-profiles`, or `--pin` can change, and route-selected high-risk or parallel legs override only the profile declared for that leg. Strong plan convergence uses `deep`; thorough implementation-risk exploration may deliberately use `light` while a failure-mode review uses `deep`.

---

## §3. Hard Cross-Document Invariants

1. Explicit graph selection takes precedence over the intensity recipe. §1.1 budgets selected checks; QA alone opens no stage or dispatch depth.
2. Quick means one-session micro-plan, plan-check-lite, and verify-lite carrying the adversarial stance (§1.1). Requiring a durable plan, an added independent pass, or parallel/cross-harness reviewer fan-out for a small `direct`/`quick` task is still drift; the universal adversarial stance is a posture inside the existing check, not a new stage or session.
3. Adversarial means thorough plus a selected external adversary, failure-mode, security, or claim-verification pass. `standard + external/Codex` is not the definition.
4. Code has no fact-checker.
5. Do not hardcode code-test to thorough or parallel QA on every call; scale final verification from intensity-derived rigor. Registry-v6 `parallel_groups` alone declare an anchor's intensity-specific width, profile, perspective, join, and independence axes. At `strong` or higher, assembly defaults to realizing each eligible declared group on a retained anchor, including reduced `--graph` routes; two-way is the baseline unless the registry widens it. Width stays 2–4, is selective rather than universal, and never applies to `direct`; at `quick` it reaches the bootstrap layer alone — the two frame legs before owner launch — and not quick's work graph, which stays exactly one `one-shot` node.
   Missing review consumers or auxiliary arbiters are restored from the group's
   unique safe recipe consumer, with existing gates, scopes, and fan-in; compose
   reports the addition. Only unsafe or ambiguous completions remain warnings
   (`WORKFLOW §0.2.1`). Standard/lower and sealed historical graphs keep their shape.
6. `--no-fact-check` and `--no-style-audit` must not leak to unrelated capabilities.
7. An external review wrapper is not the reviewer; separate the independent engine from the mechanical orchestrator.
8. New or strengthened instructions, rules, and hooks preserve their intent and reproducible technical rationale inline or in the commit message. Drills are the strongest executable preservation of intent.
9. Never reduce a semantic requirement to token or regex rules without verifying that meaning is preserved; see `DESIGN_PRINCIPLES §0.7`.
10. Token pressure is orthogonal to intensity and cannot reduce graph, depth, dispatch, model role/profile, assurance, required guards, or input context.
11. Primary routing is semantic (`WORKFLOW §0.2`): new empirical work keeps the execution capability primary, and secondary capabilities never substitute for it. Native sub-agent restrictions and registered headless-dispatch restrictions are separate delegation surfaces (`OPERATIONS §5.10`); extending one to the other requires verified runtime evidence, and the fallback is inline execution with the reason recorded.
12. Two assurance properties are intensity-independent: (a) every review that actually runs carries the refute-by-default adversarial **stance** of §1.1; (b) an independent pass declares and records its actual independence axes. Separate context and persona remain required; automatic frame pairs and width-two groups other than review groups also prefer a different harness only as a tie-break among ungated candidates of the same quality band, and width-two review groups only after the usage share, with a recorded same-harness reason when no such alternative exists, a review group's usage share prefers it or a pin selects it. Independent review needs another model, not another harness: when same-harness legs resolve to one concrete model, or a review leg to its producer's model, only the selected leg may use the next declared profile whose configured model differs; a single review leg without one goes to the next harness the gate and band admit, else runs that model with the fact recorded; a leg sealed at `top` keeps its tier and records that. Explicit `--profile`, `--explicit-profiles`, and harness/profile-only pins remain eligible for rotation; only a concrete model pin or capacity-retry-chosen model is preserved. Traversal skips profiles configured to the sibling's or producer's model and skips `top` and `mini`; profile order is a decision rule, not a quality ranking. Width-three-and-wider groups keep their rules; if no alternative is eligible, the sealed profile runs immediately and the reason is recorded. Only the registry may select or widen a group, and neither property converts `direct` into added sessions or widens quick's work graph — quick's direction-setting is a separately declared layer before owner launch, not a widened group inside it.
13. Conditional follow-ups are route-sealed owner postconditions. They cannot be
    inferred from hooks, silently omitted while their readiness condition is
    true, or represented as an extra dispatch depth. A false condition records
    the declared skip without changing primary completion.
14. Process exit is not workflow completion (`WORKFLOW §0.6`). One portable
    state machine governs every tracked workflow; a capability declares stage
    graph, terminal nodes, and human gates but never redefines continuation or
    completion. `COMPLETE` is reachable only after every declared terminal node
    holds its completion gate, `BLOCKED_HUMAN_GATE` never advances
    automatically, and no failed stage advances a downstream one.
15. Every non-terminal stage declares exactly one continuation — `inline-next`,
    `supervised`, `human-gate`, or `monitor`. A detached resource node must be
    `supervised` and may never be terminal. A graph that violates this is
    rejected at route compile and at launch, not repaired at runtime. The
    continuation supervisor is one shared implementation
    (`OPERATIONS §5.12`); exactly-once advance is claim-based and restart-safe,
    and no model sleep loop or arbitrary detached shell substitutes for it.
16. A steward session holds no launch, gate, write, or approval authority over
    another root; peer messages are advisory and the ledger is the only record
    (`OPERATIONS §5.14`).
17. Registered `code-test` results bind to the effective source subject through
    admission, registration, launch, completion, and downstream gate currency.
    Each content digest keeps its own finite verdict budget across route
    lineage; A→B→A does not replenish A, and the source epoch keeps A's old
    marker historical. Unknown legacy PASS rows cannot satisfy a changed-source
    gate. Live/unsettled protections remain lineage-wide, and test owner-closure
    is unavailable.
18. Task-branch publication, matching PR creation/update, and final-head CI
    observation belong to a depth-1 `autopilot-code` owner whose route seals a
    complete entry scope or none; a sealed `report` scope withholds it. This route authority supplies tool capacity; the owner
    performs publication only when it is part of the actual requested task.
    Request wording is not a second authorization test. Stage/review worker scope excludes publication. Main integration, merges,
    release, installation, and worktree cleanup stay with the supervisor.

Token-budget accounting is observation, not attribution. Hook invocations,
zero/emission outcomes, exact inserted-directive UTF-8 bytes, and monotonic
exact-session runtime counter deltas remain separate fields; none may be named
or derived as savings, billing cost, or ROI. Directive token counts remain
unknown unless an exact tokenizer for the actual payload is recorded with
runtime/model/version provenance. Accounting state must be content-free,
hashed by session, atomically updated under a bounded lock, bounded to 8 KiB per
file / 256 files / 2 MiB total with oldest-first aggregate pruning, and always
fail open without changing hook output. L2 diagnostics are on-demand only.

Dynamic token-pressure policy is an isolated experiment surface. Production
reinjection remains the static transition-only policy; production hooks and
runtime config must not import, activate, or fit an offline candidate. Paired
control/static/dynamic evaluation keeps input, model effort, intensity,
dispatch/depth, QA, required checks, and safety gates identical, performs no
input pruning or online/RL fitting, and may return at most
`eligible_for_user_review`. Adoption requires explicit user review and a later
spec/code cycle.

When adding an invariant, add its mechanically expressible portion to deterministic tooling or regression tests. Human source review owns semantic and wording consistency.

## §4. Cross-Document Verification Ownership

- Manifest, name, and path drift: `python3 tools/build-manifest.py --check`
- Runtime-native projections: each adapter's `sync-native-* --check`
- Canonical-to-adapter boundary: `tools/check-adaptation-boundary.sh`
- Skill structure and invocation: `tools/skill-conformance/check.sh`
- Installed runtime surface: `harness verify`
- Value proposition, information order, and semantic equivalence: human review; no automatic prose fix

### §4.0. Report Bundle Publication Contract

New published reports use `capabilities/report-bundle-manifest.schema.json`
schema v2. It is content-neutral: prose-only research reports are valid when
`index.html`, `REPORT.md`, every other internal document/asset, and their
SHA-256 values form a closed inventory. Local HTML, Markdown, and CSS links
must remain inside the report root and resolve; symlinks, missing or unlisted
files, root escapes, and hash mismatches fail closed.

The v1 `capabilities/report-manifest.schema.json` remains the compatibility
contract for 48 kHz media reports. In v2, media evidence is conditional: an
empty media set is valid, but once a sample is declared it requires the 1:1
audio/waveform/spectrogram/playback set, actual decode/playback validation,
and inventory-bound hashes. Publisher and dry-run backfill receive explicit
project, experiment, and version values and never infer version from paths or
timestamps.

Read-only report status is a separate projection over recorded evidence. It
distinguishes an absent report from an existing report whose work cycle is still
open. Fleet shows meaningful observations in the user's language inside the
owner card; internal reason codes remain available in structured diagnostics.
The owner's NOW and resource rows share the same observed location judgment.
An empty registered log has no output freshness; its creation time describes
the file, without a progress claim.
It keeps scientific verification (`PASS`, `FAIL`, or unresolved), operational
completion (complete, pending, blocked, unknown, or not applicable), and
required-input observation (confirmed, failed, or unresolved) as independent
axes. A current authoritative `FAIL` remains `FAIL` when work completed or
resources ran successfully. Missing, stale, malformed, conflicting, or
wrongly bound evidence cannot produce `PASS`; prior verdicts and report bytes
remain unchanged. Bind every displayed judgment to the exact selected report
artifact revision and input digests through existing lineage and currency
readers. A status query reads existing completion and obligation state without
creating a verification round, route, proof, input, publication, or durable
display record. Execution compatibility does not attest evidence
integrity: read observations retain tombstones, hash/history conflicts, and
unverified lineage independently of execution permission. A terminal review
FAIL needs its exact readable attempt and input binding, not a PASS completion
marker. Historical verdicts require bytes bound to the historical evidence
digest; unavailable originals remain unresolved. Required input observation
is confirmed only when every required peer input/output was observed, even
when another peer establishes FAIL. Existing unverified/fallback limitations
travel with the read payload without adding execution requirements.

Schema v2 stays exact: experiment logs, report documents, and media are ordinary
members of `files[]`; adding them never adds manifest properties or creates a
new schema version. A publishable experiment bundle keeps original logs under
`logs/`, canonical report/navigation documents at the report root, and evidence
under `media/`. Turso receives only stable bundle/document identifiers and a
manifest snapshot digest. It never receives original log, report body, media,
or an absolute bundle path. Receipt v2 is likewise IDs-only.

Published HTML is scriptless. The verifier rejects every `<script>` element,
active embedding elements, inline event handlers, `srcdoc`, script URL schemes,
and refresh redirects in HTML/SVG/XML. Consumers serve verified pages with CSP
`script-src 'none'; form-action 'none'`; only `<a href>` may be remote
navigation, while every other resource-bearing `href`/`src` stays in the closed
inventory. A playback page binds declared media through actual DOM media/link
elements. Declared audio is WAV, MP3, or OGG and must expose a decodable audio
stream. Waveform and spectrogram evidence is PNG, JPEG, GIF, or WebP with valid
magic and a decodable image stream. Every format uses the same bounded,
shell-free `ffmpeg -xerror` path. Missing ffmpeg, duplicate sample kinds, or a
decode/playback failure is an integrity failure. A serialized manifest is at
most 1,048,576 bytes; `files` and `media` are each capped at 10,000 rows.

Publication copies into a sibling staging directory, hashes each regular
single-link file through one descriptor, verifies the closed staged inventory,
and uses an atomic same-filesystem no-replace rename. Shared directory
publication uses `utilities/atomic_publish.py`: prefer `RENAME_NOREPLACE`;
on `EINVAL`, `ENOSYS`, or `EOPNOTSUPP`, recheck destination absence and use
ordinary atomic rename while holding the publication lock. Bundle publishers
share a persistent parent lock; producer operations retain their existing root
admission locks. Locks serialize cooperating writers, including empty-directory
collisions; concurrent mutation by an unrelated writer is outside this fallback's
exclusivity guarantee. Other syscall errors remain failures. Regular-file
publication retains its exclusive create or no-replace hard link.
Existing identical
versions are unchanged; collisions fail closed. Consumers mount the bundle root
read-only. A periodic full verifier records per-bundle state only on a health
transition (`healthy|broken|checking` with machine reason codes); unchanged
health causes zero per-bundle writes. One separate bounded global heartbeat per
run proves monitor liveness and freshness. Transient root/NFS unavailability is
not rewritten as integrity loss.

Existing-note backfill uses the authoritative 38-bundle census and emits only
ordered `document_id` to existing `note_id` mappings. It validates canonical
source path, manifest hash, hierarchy, unique note identity, and canonical
project-root device/inode before producing an IDs-only dry-run request. Missing,
extra, duplicate, ambiguous, aliased, or order-mismatched rows reject the whole
candidate. Apply belongs to Cairn and may write only bundle/document/link/health
rows; the `l2_notes` row count, IDs, bodies, revisions, cards, parents, and pages
remain byte-identical. Link rewriting is consumer-owned presentation only and
never weakens the producer's exact source hash proof.

### §4.1. Report Figure Evidence Contract

Report spectrograms separate the computation contract from the communication
contract. A metric may use a narrow analysis interval such as
`METRIC_BAND_HZ = (20, 1000)` while the report figure independently uses
`FIGURE_BAND_HZ = (0, 24000)` for 48 kHz audio. Analysis crops and metric helper
defaults must never flow implicitly into plotting functions; figure-band
arguments are explicit at the report boundary.

Every report spectrogram has a machine-readable manifest entry with
`sample_rate_hz`, `min_hz`, `max_hz`, `dynamic_range_db`,
`shared_scale_per_figure`, and `colormap`. The 48 kHz full-band report profile
is fail-closed: it requires exactly `sample_rate_hz=48000`, `min_hz=0`,
`max_hz=24000`, and `shared_scale_per_figure=true`. Missing or mismatched
metadata prevents completion.

Band-sensitive claims, including full-band, broadband, and high-frequency
language, must name figure or metric evidence whose recorded range contains the
claimed range. High-frequency prose must attach an explicit Hz/kHz range to
the high-frequency term (for example, `high-frequency (8–24 kHz)`) and match
its manifest range; this avoids trusting an unrelated or unobservable annotation.
A low-band metric cannot support a full-band claim. The report
figure verifier scans prose as a discovery backstop and checks the registered
claim-to-evidence mapping; this deterministic gate does not replace human
semantic review.

After generation, visually inspect at least one representative PNG per
spectrogram figure group and record evidence for a 0–24 kHz y-axis, readable
ticks and labels, a colorbar, and a shared comparison scale. The verifier also
checks that this evidence is present and positive; it cannot infer visual
truth from file existence alone. The portable checker is
`tools/figure-semantic-verify.py`, exposed by runtime-native figure-generation
tool contracts where supported.

### §4.2. Verification Command Shell Portability

Verification and scan commands must not depend on the invoking login shell's
dialect. The interactive default here is zsh: it does not word-split unquoted
variable expansions, so a newline-joined file list silently collapses into one
path, and Bash-only builtins (`mapfile`/`readarray`, `<<<` here-strings) fail
outright.

- Pass file lists null-delimited — `find … -print0 | xargs -0 …` — or through
  the canonical helper `utilities/verify-files.sh` (POSIX sh, safe under
  direct zsh/bash execution, deterministic C-locale order, prune/name-glob
  filters, xargs exit-status propagation).
- Do not use Bash-only syntax in inline tool calls or in snippets that agents
  copy into their shell. A script that genuinely needs Bash declares a
  `#!/usr/bin/env bash` (or `/bin/bash`) shebang and is executed, never
  sourced into the calling shell.
- A multi-file verification helper must pass an explicit dual-shell smoke:
  byte-identical output when executed by sh, bash, and zsh
  (`utilities/verify-files.test.sh` is the reference pattern).

### §4.3. Worktree Build Residue Hygiene

A build run inside a linked worktree must not leave untracked artifacts that
pollute `git status` and block guarded cleanup.

- The essential fix belongs to the project's build configuration (for
  example, pinning the dependency-tracing root to the primary checkout so
  stubs are never written into the worktree). Prefer it whenever available.
- The deterministic defense layer is `utilities/worktree-residue.py`. The
  project declares residue globs in `<worktree>/.agent-build-residue` (or the
  orchestrator passes `--glob`); `--check` reports, `--clean` removes.
- The helper is fail-closed: only untracked, non-ignored, pattern-matched,
  worktree-contained paths are removable; symlinks are unlinked and never
  followed; zero patterns refuses to clean; every removal is appended to
  `<agent-home>/.dispatch/build-residue.jsonl`.
- `--clean` is an explicit orchestrator action run before
  `worktree-cleanup.py`; it does not change guarded-cleanup eligibility
  semantics, it only replaces the manual deletion step.

### §4.4. Installed-Layout Regression Trigger

A change can pass every check under an isolated worktree environment and
still break once the harness runs from a real installed release layout
(`AGENT_HOME`/`XDG_STATE_HOME`/`XDG_DATA_HOME` pointing at an installed
copy rather than an unset, checkout-relative default). `tools/
installed-layout-triggers.tsv` is the single owner of which diff shapes
require an installed-layout regression run before landing — this document
does not duplicate that rule list, only the obligation and its consequence.

- When a diff fires a rule in `tools/installed-layout-triggers.tsv`
  (checked with `tools/check-installed-layout-trigger.py --base <rev>
  --head <rev>`), run the affected suites under the `installed-layout`
  isolation profile (`tools/run-tests.py --isolation=installed-layout
  --select <glob>`) before the change lands.
- CI runs `tools/check-installed-layout-trigger.py` in the `install-lifecycle`
  job and reports which rules fired for the diff; `--assert-ran <marker>`
  exists for a caller (a future CI step or a runbook) that can prove the
  installed-layout suites actually ran, and turns a fired-but-unproven
  trigger into a hard failure. Wiring that proof automatically into CI is
  not yet done — the reporting step is the trigger detector, not (yet) a
  hard gate.
- Suites that genuinely need the installed-layout profile to pass (not just
  when this rule fires, but as a standing requirement) are declared in
  `tools/test-isolation.tsv`, never inferred silently.

### §4.5. Detached Helpers Started by a Test

A helper Hearting starts in its own session (an obligation runner, a watcher,
a resource observer) outlives its caller by design. Started under a test, it
ends with that test: each detaching spawn site passes its child to
`utilities/detached_lifetime.py` `bind`, which finds the nearest Hearting test
among the caller's ancestors: a test file inside a tree that carries that module,
or `-m unittest`/`pytest`/`node --test` working in one (a helper recorded under a
test passes that test on; a test-shaped program elsewhere, such as a user's
`run_test.py`, is not a test). When that process ends, however it
ends and whether or not it ran through `tools/run-tests.py`, a reaper kills the
recorded children and their descendants. Outside a test `bind` records nothing,
so production lifetimes are unchanged. A new detaching spawn site calls `bind`
the same way.

## §5. Skill Output Convention — T1/T2/T3

Every autopilot capability and `analyze-project` follows this artifact structure. Existing artifacts keep their legacy flat layout; new invocations use this convention.

### §5.1. Workspace Assumption

Skills run from the project root. Resolve the project-wide write surface with
`utilities/artifact-root.sh`. In a linked task worktree this selects the
primary worktree's canonical root using `CORE.md` §3. Discovery stays
read-only. `analyze-project`
reads the current source checkout and `autopilot-code` mutates code there.
Deliverables use the person's stated path, then an existing project location for
the kind, then the default: the repository for code, the project folder for a
document, and the cycle result location for design, research and experiments.
Draft/refine/apply write the document target. Media, design handoff and research
report workers can write a non-tracked project path through `render-output`,
keeping a cycle copy and its location in `target.json`; experiments use the
published report bundle. Tracked source is replaced only by approved code work
in its own work tree after the read-only `deliverables apply-check`. The list
does not copy or move results. Planning, material analysis, reviews, pre-change
copies and history live below the canonical artifact root. Each process record
identifies its target path and version (a source commit or captured content
hash); the runtime reads it into the deliverables list (`core/CORE.md` §3).
Cross-project work changes cwd to the selected project.

Non-Git cwd resolution never inherits a strict ancestor's root by mere
discovery. The cwd's own root (`.agent_reports/` or legacy `.claude_reports/`)
is used first when present — self is not inheritance and needs no marker.
Beyond that, a strict ancestor's root is inherited only when that ancestor
directory also holds an `.agent-workspace` marker file; an empty file is
sufficient, and an optional `scope:` comment is for human readers only. Absent
both, the root is `<cwd>/.agent_reports/`. This Git-worktree resolution path —
primary worktree wins — is unchanged by the marker rule.

Artifact directories are gitignored in every tracked repository, including
`<agent-home>`. Add `.agent_reports/` to
`.gitignore` on first creation; treat legacy `.claude_reports/` similarly.
Runtime grounding state (`.capability-grounding/`, `.route-grounding/`,
`.spec-grounding/`, `.core-grounding/`) is likewise never tracked. New spec-read
markers live under `dispatch_contract.state_root(environ)/spec-grounding`; old
release-local `.spec-grounding/` entries remain ignored as residue. Linked
worktrees resolve the primary checkout's canonical root; durable writes still
target it. Transient locks and untracked markers remain ignored.

Inputs come from persistent project artifacts. External raw material is first normalized through `analyze-project --mode paper|doc`; the family has no flag for arbitrary external artifact directories.

For a routed invocation, the sealed route node's `outputs` and `write_scope`
select the artifact locations. `AGENT_ARTIFACT_OUTPUT_DIR` is the cycle base;
it does not imply a capability folder. Source scopes resolve in the route
worktree. Explicit CLI paths retain their argument meaning, and route-free
invocations keep the standalone defaults below.

Repository copies and test scratch that one stage uses and discards belong in
system temporary storage (`mktemp -d`), removed by the command that made them.
Execution environments, package/model caches and external checkouts kept for
later work belong in the project runtime home, an explicitly selected
dedicated absolute runtime directory outside the source, artifact, and
artifact-parent project roots, or the generated non-Git runtime below. Git and
unknown-kind launches retain the
sibling `.agent_runtime/` of the resolved artifact root. A launch that has
validated an unversioned source defaults to
`stable_state_root(environ)/project-runtimes/<sha256(canonical-artifact-root)>`;
the digest is the full SHA-256 hex of the canonical artifact-root UTF-8 path.
Valid explicit overrides and exact inherited legacy sibling values keep their
existing meaning. A child may inherit only the exact generated non-Git default;
unsafe state resolution, source/artifact overlap, or an escaping symlink omits
the optional runtime without falling back into the source tree. Resolving
through `artifact-root.sh` makes linked worktrees share the primary checkout's
artifact identity. Launch preparation creates the selected location lazily
with its own `.gitignore` containing `*`; if the optional location cannot
safely be prepared, the launch omits its runtime hint and permission and
continues. This is not a write gate.

Raw experiment data (training checkpoints, per-sample outputs, raw results, array
or audio dumps) belongs in `raw_data_dir` (`AGENT_RAW_DATA_DIR`), outside the
cycle: `<raw_data_root>/<project>/`, from the one top-level line
`raw_data_root: <absolute path>` in the user's `compute-hosts.yaml`, where
`<project>` names the directory holding the resolved artifact root. With that line
set, `<parent>/assets/raw` is the root for a repository at `<parent>/code/<project>`
beside a folder `<parent>/assets/`; data not moved there yet is still read from the
line's path. Without a
visible, writable root clear of project and source — not home itself or a folder
holding it; below home, with no dot folder on the way — it is the runtime
location itself, so checkpoint paths stay unchanged. Below it, checkpoints use
`experiments/<slug>/runs/<run>/ckpt/` and cycle data `campaigns/<campaign>/<cycle>/<path below artifacts>`; launches create
(with a missing `assets/raw`) and grant only the project folder; one a launch
made is removed when that attempt closes, if it holds at most the empty dot
folders a sandbox leaves and no open attempt of
the project remains. A route node's declared output stays at its
declared path. Keep reports, tables, figures, summary numbers, configs and
provenance in artifacts; records point to raw files with their path below
that root, SHA256 and byte size: the hash is the identity, the path only
says where they are now. For the cycle's own folder there the first close writes
this by itself (`raw-data.location.json` and `raw-data.files.tsv` in
`artifacts/_internal/directory-bundles/`). Use job-scoped cache variables when
isolation is needed. Dataset bulk copies should generally be referenced by path
and hash, without automatic classification or copying.
`utilities/artifact_reader.py audit` (`scan`, `hash`, `move-list`, `remote-measure`,
`remote-compare`, `inventory`) reads artifact folders without changing them and lists what could move
to `raw_data_dir`; checkpoint and seal results carry `raw_data` or `raw_data_warning`
when raw output piles up in a cycle. When the raw data root falls back to the runtime
location, the runtime guidance line and the launch receipt name that fallback and its reason.

### §5.2. Tier Definitions

| Tier | Meaning | Location |
|---|---|---|
| **T1 primary** | Core index, artifact outputs, the deliverable when its kind's default place is the cycle, and references to project deliverables | Artifact directory root; deliverables otherwise stay at their project paths |
| **T2 secondary** | Chapters, strategy, analysis, logs, and supporting assets read as needed | Named subdirectories |
| **T3 tertiary** | Reviews, raw metadata, and version snapshots rarely read directly | `_internal/` |

The underscore keeps internal data visible but de-emphasized; a dot directory would hide it too strongly.

### §5.3. Standard Shape

```text
<artifact-dir>/
├── pipeline_summary.md
├── <T1 artifact outputs and references to project deliverables>
├── <T2 subdirectories>
└── _internal/
    ├── <capability-specific review directories>
    ├── <raw metadata>
    └── versions/v{N}/<changed files>
```

For spec updates and route-backed document/research refinement, snapshots are
machine-prepared from the exact current bytes before the first canonical write.
A model must not allocate a version or copy a snapshot by hand. One route
reuses one `v{N}` directory for every changed file in the same artifact.

### §5.4. Capability Mappings

#### §5.4.1. Research

The standalone default `$AGENT_ARTIFACT_OUTPUT_DIR/research/<topic>/` contains T1 `pipeline_summary.md`, `pipeline_state.yaml`, `00_briefing.md`, and numerically ordered report chapters; T2 `analysis_summary.md`, `cards/`, `code_resources/`, and `figures/`; and T3 search results, batches, access classification, chaining, code search, prefetch, reviews, and versions under `_internal/`. A routed invocation follows its node's declared outputs. A `direct` route has this output directory only when it delivers a requested result (`delivers: deliverable`), and its start prints it; other direct research records in the daily journal and opens no cycle.

The report is the deliverable when research was the request; the route's optional
`delivers` (`deliverable` or `reference`) states the purpose first: compose
`--delivers` for a route opened without a plan, or the approved leg's `delivers`.
Research started under non-research work is material. An unstated purpose in a
standalone route or mixed plan remains a candidate until a person confirms it;
follow-up research takes its parent's `delivers`.

#### §5.4.2. Documents

The document itself stays at its stated project path, or directly under cwd
when no location was stated. Its first draft, integration and polish update
that file in sequence. The standalone record default
`$AGENT_ARTIFACT_OUTPUT_DIR/documents/<date>_<name>/` contains T1 pipeline state,
summary and target/version references; T2 `strategy/`, `analysis/` and supporting
assets; and T3 reviews, audits, discarded variants and major-refine pre-change
copies under `_internal/versions/v{N}/`. Direct minor edits keep their existing
snapshot-free policy and record the target/version in `pipeline_summary.md`.
Routed invocations distinguish target-document writes from cycle record
outputs. Existing sealed targets retain their binding.

#### §5.4.3. Code Track — Flat `spec/` and Cycle Outputs

One repository normally has one flat `spec/`. Only a monorepo with independently delivered components and separate PRDs uses `spec/<component>/` and `plans/<component>/<cycle>/`.

```text
spec/
├── prd.md
├── ship.md
├── stack.md
├── design/
├── pipeline_state.yaml
└── _internal/versions/v{N}/prd.md

standalone code work-cycle/
├── pipeline_summary.md
├── plan.md
├── checklist.md
├── dev_logs/
├── test_logs/
└── _internal/            # plan, dev, and test reviews
```

Routed code stages use the exact outputs declared by each route node; a plan
stage may write `plan.md` and `checklist.md` at the cycle output root.

`prd.md` is always current. Every transaction that changes an existing
`prd.md` snapshots its exact pre-image before the transaction command can
overwrite it; initial creation and no-op updates create no version. Minor edits
still append to pipeline history, and five accumulated minors trigger an audit
alert. Code history uses git rather than `autopilot-refine` by default.

#### §5.4.4. Project Analysis

`analysis_project/code/` and `analysis_project/paper/` are flat and cumulative per project. `analysis_project/doc/<name>/` is per task because document inputs vary by reviewer, template, patent, or other source set. Each mode keeps user-facing overview and analysis at T1/T2 and raw scans or QA under `_internal/`.

### §5.5. Legacy Compatibility

For a new or empty directory, create the modern layout. On re-entry, the presence of `_internal/` selects modern behavior; otherwise main-level review directories or sibling `_v{N}.md` files select legacy behavior. Preserve the detected shape. Migrate only on an explicit user request through a one-off helper.

New route-owned output may be created only in the capability buckets listed in
§6.5. `autopilot-refine`'s `target-artifact` scope resolves to
`documents/<artifact>/**` or `research/<artifact>/**`, or to an existing document
in the route's project, including an unversioned folder (its snapshot stays in the route's cycle);
an ad-hoc top-level artifact folder such as `rebuttal/` is input or legacy state,
never a new output target.

### §5.6. Authoring `SKILL.md`

This section applies to orchestrator-level capabilities that create artifact directories, not sub-capabilities operating inside them.

- Express output locations through tiers and convention-relative directories rather than brittle absolute paths.
- Include one pointer to this section.
- Use exactly one `## Reference Index` table with file, load timing, and obligation columns. Do not split required reads from a reference map or weaken a mandatory resource into a filename-only pointer.

### §5.6a. Quantitative Skill-Design Rules

| Rule | Requirement | Scan columns |
|---|---|---|
| `SKILL.md` body | Under 500 lines | `body_lines`, `line_ok` |
| `references/` | One level, no nested directories | `ref_dir`, `ref_depth_ok` |
| Invocation frontmatter | Manual-only uses `disable-model-invocation: true`; parent/pipeline or subagent-preloaded Skills remain model-invoked; entry routers remain model-invoked and include a concrete English “Use when” trigger plus a “Not for” boundary | `disable_model`, `invocation`, `use_when` |

The 13 manifest `entry-router` Skills are compact pre-approval routers. Each
router is limited to 4,096 UTF-8 bytes, their aggregate is limited to 53,248
bytes, and its single `## Reference Index` exposes exactly one post-approval
owner edge. Procedure detail belongs in that one-level owner reference. Report
static bytes only; do not infer token, billing, cost, savings, or ROI.

`harness-manifest.json` owns each capability's invocation class, positive
trigger, and exclusion boundary. `tools/skill-conformance/invocation-policy.tsv`
is a generated registry projection, and `tools/skill-conformance/check.sh`
compares every adapter realization with it before merge. Generic or circular
triggers such as `Use when needed` and `Use when invoking the portable ...
capability` fail conformance. `disable-model-invocation: true` is a hard boundary
that also blocks programmatic Skill calls and subagent preload, not a
recommendation-strength knob. `user-invocable: false` controls menu exposure
separately. The 13 current parent-invoked sub-Skills are not projected into the main
session's native Skill list (`harness_manifest.main_hidden_skill_names`); stage
workers read their `adapters/*/skills/<name>/SKILL.md` by path, and each still
identifies its owning parent and top-level exclusion. The 12 entry-router
Skills are explicit-only (`harness_manifest.explicit_only_skill_names`): the
person starts them by name (Codex `$name`, Claude `/name`, OpenCode `/name`
command) or the main session reaches them through `hearting run
capability-route compose`, but their name and description are not in the model's
per-request Skill list. Codex sets `policy.allow_implicit_invocation: false` in
`agents/openai.yaml`, Claude sets `disable-model-invocation: true`, and OpenCode,
which has no such switch, drops them from its Skill projection and keeps the
native command. Three Skills stay in the model's list. The model-entry Skill
`open-route` is the first step of the primary route: the model calls it before
any other step to open asked-for work as a route, and the person does not
(Claude `user-invocable: false`, no OpenCode command), so its trigger starts
with `Use FIRST` and its body is the contract's `Portable Procedure` word for
word. The model-support Skills (`session-tidy`, `interview`) are helpers, not
primary entry candidates. `DESIGN_PRINCIPLES §10`
owns the qualitative design tenets.

The conformance gate enumerates the portable capability domain and checks every
active Claude, Codex, and OpenCode Skill realization. Runtime-specific
frontmatter is interpreted by an explicit adapter rule; it never permits one
adapter's successful scan to stand in for another. Bootstrap, discovery, and
hook budgets are separate and canonical in `ADAPTATION §6.1`.

### §5.7. Backward-Compatible Detection

```bash
test -d "<artifact-dir>/_internal" && CONVENTION=modern || CONVENTION=legacy
if [[ $CONVENTION == legacy ]]; then
  REVIEWS_DIR="<artifact-dir>/strategy_reviews"
  VERSIONS_PATTERN="_v{N}.md sibling"
else
  REVIEWS_DIR="<artifact-dir>/_internal/reviews"
  VERSIONS_PATTERN="_internal/versions/v{N}/"
fi
```

Always create `_internal/` for a new artifact, even when empty, to mark modern layout.

## §5.8–§5.11. Operations

Pipeline lock, git preflight, worktree dispatch, and `<agent-home>` push policy live in `OPERATIONS.md` with numbering preserved.

## §6. Autopilot Flow Matrix

`WORKFLOW.md` owns detailed routing. This section preserves family-wide operational boundaries.

### §6.1. Work-Nature Matrix

| Work | Prior research/analysis | New intent | Asset work |
|---|---|---|---|
| Documents | `autopilot-research` plus paper/doc analysis | `autopilot-draft` | `autopilot-refine` |
| Code in any product shape | Research plus code analysis | `autopilot-spec` with PRD, architecture, and skeleton | `autopilot-code` adds logic over the scaffold |
| One-shot ML prototype | Code-analysis experiment inputs plus prior RUNLOG | No spec for the fast cycle | Iterative `autopilot-lab`, graduating to code |
| Visual design | — | `autopilot-design` | Repeat design cycles |
| User profile | — | `analyze-user --mode init` | `analyze-user --mode update` |

Project experiment conventions are the first source for coding behavior; the saved coding-convention preferences delivered by bootstrap-context are the cross-project fallback.

### §6.2. Common Invocation Shapes

```text
# Research and experiment
autopilot-research? → analyze-project(code)? → autopilot-spec(research/cli) → autopilot-code → autopilot-lab ↻

# Library and CLI productization
analyze-project → autopilot-spec(library/cli) → autopilot-code ↻

# Documents
autopilot-research? → analyze-project(paper/doc)? → autopilot-draft → autopilot-refine ↻

# Apps
autopilot-research? → analyze-project(code)? → autopilot-spec(app) → autopilot-design? → autopilot-code ↻ → autopilot-ship
```

### §6.3. Separation by Work Nature

Draft and refinement are separate because refinement may compare across prior documents. New and existing code share one implementation flow because only code state changes. Spec and code remain separate because product decisions and skeleton generation differ from logic implementation, while app/library/api/cli/research remain modes of the same spec capability.

### §6.3a. Atomic PRD Updates

Update every affected textual contract and architecture diagram in one transaction.

| Change | Bundle |
|---|---|
| API endpoint, body, or error | API contract, Component, optional Sequence |
| DB entity or field | Data model, backend Component, optional ER |
| UI flow | UI flow, frontend Component, optional Activity |
| External service | Auth contract, Deployment, deploy record, `.env.example` |
| Stack replacement | Stack decision, Component, Deployment |
| State model | Data model, optional State |
| Public library API | Public API, examples, compatibility and semver, module Component |
| CLI command or option | Command, option, exit code, README example, command-tree Component |

App and API modes include Component and Deployment by default. Library Component is optional. ER, Sequence, Activity, State, and Class appear only for complexity or explicit request.

### §6.4. Context Auto-Detection

Code, spec, lab, research, and design inspect their state file to distinguish new work from re-entry, classify the requested stage from the prompt, and present one concise confirmation surface where the capability contract requires it. Each capability's `Context Auto-Detection` section is the source for its stage names. Draft and refine remain separate work types rather than automatic stages of one capability.

### §6.4-staleness. Analysis Refresh

After code changes, `autopilot-code` Step 7 directly updates a small one-module or signature change in `analysis_project/code/`. New modules, model directories, cleanup, or experiment-input changes invoke incremental `/analyze-project --mode code --skip-qa`. Incremental analysis reads `_last_run.yaml` and reanalyzes changed files by default; `--full` redoes everything. Explicit `--no-analyze-update` skips the step.

### §6.4-legacy. Code Context

When `spec/pipeline_state.yaml` exists, read it and activate every applicable app, library, API, CLI, or research mode rule. Without it, infer only lightweight context from cwd signals. App adds design critique, guarded migrations, and deployment awareness; library adds semver/export/example checks; API adds contract and auth security checks; CLI adds command/I/O/exit-code checks; research adds reproducibility and expected-metric checks.

### §6.5. Output Locations

| Capability | Output |
|---|---|
| research | standalone default: `research/<topic>/` |
| project analysis | `analysis_project/{code,paper,doc}/` |
| spec | `spec/` |
| ship | `spec/ship.md` plus runtime source config at project root |
| standalone design | `designs/<name>/` decision record; live app file is the sole token contract |
| spec-owned design | `spec/design/` decision record |
| code | standalone default: `plans/<date>_<slug>/` |
| lab | standalone default: `experiments/<date>_<slug>/` plus `_RUNLOG.md` |
| draft | Project document from the first draft; `documents/<date>_<name>/` holds process records and target path/version references |
| refine | Project target stays in place; pre-change copies and history stay in cycle records under `_internal/versions/v{N}/`; direct minor edits update history only |
| note | Run logs in artifact root plus routed cards and digests under the configured notes target |
| apply | Real source outside artifact root; git branch and commit provide versions, with apply logs under the cheatsheet artifact |

**W7C cycle layout.** Standalone defaults above are bucket-relative. A routed invocation resolves the selected node's declared outputs under `campaigns/<campaign-locator>/<cycle-locator>/artifacts/`; it does not reconstruct a capability bucket. New design routes use one flat cycle-local `designs/` directory with `01_refs`, `02_tokens`, `03_components`, `04_review`, and `05_handoff`; the producer cycle is already the outer boundary. Previously sealed `designs/<cycle>/...` payloads keep their exact path and remain readable. The machine-managed `.cycle.json` beside `artifacts/` binds that locator to stable IDs and records its start time (see `core/CORE.md §3` and `producer_lifecycle` in `capabilities/topologies.json`). Only `spec`, `analysis`, and explicitly promoted `research` reach the immutable `shared/` tree, via `admit-shared` from a sealed cycle.

**Campaign or cycle.** A cycle is the deterministic D-23 unit of one route's work; a campaign is the agent's proposal for the work stream. `--campaign-key <stream>` names a campaign explicitly (a folder name or close spelling joins the matching active stream). An explicit satisfied key reopens at start. Without a key, `compose` checks this session's latest route in the same artifact root, then the folder's sole active stream. Closed candidates are skipped and work with no folder stream to join stays unassigned. A root with no active stream can open one named after the project folder if that key is unused. When existing active streams leave an ordinary default unresolved, `compose-campaign-key-required` lists the choices. `--parent-cycle` inherits the predecessor's campaign and `--unassigned` opts out explicitly. The same `compile` option remains optional. The sealed route carries the choice to the owner's `begin`. Explicit `begin --campaign-key`/`--campaign` remains supported and must agree with the route and parent. With no selection, `begin` uses the root's `_unassigned` campaign with `degraded=true`; this container asserts no shared goal. A new campaign's locator, slug and title come from its key (`<date>_<key-slug>`, `slug_source=campaign-key`); the route slug names only the cycle under it. `--parent-cycle` may name an open or sealed cycle of the same active campaign and records its state at admission. It carries causality only, never permission to consume mutable inputs or skip completion gates. A partial `compose --graph` reuses same-named omitted outputs from the selected parent (else campaign history), sealing them as node `input_sources` on the `[경로]` card and stage brief; `AGENT_ARTIFACT_PARENT_OUTPUT_DIR` names the parent's output folder, else that of the sealed `input_sources`, and is unset when the route has neither. A fresh frameless graph takes frame briefs only from an explicit parent or `--route-plan` proposal; locating an input approves no direction. Nothing found leaves the route unchanged. A borrowed `capability:stage` part seals `part`, `part_io` (original name → path in this route) and, when its catalog row declares one, `start_approval` on the node; a route that uses no catalog part carries none of them. A linked child may produce output while its parent is open, but final manifest admission waits for the parent to seal; use the shared key without a parent edge for independent work. Name the stream, such as `tts-v6-release`, in the key and the bounded task in the date-free slug; record the predecessor and exact input revision to preserve why the next cycle exists. Session, capability and route-family identity never imply one campaign. Existing campaigns are unchanged; artifact-path-contract §27.2 owns the complete contract. A cycle's work closes in the order `complete` → `close` → `finalize`; a cycle sealed before its route closed cannot become `completed`, and campaign closure discloses it as `sealed-unproven`.

**Campaign size.** A campaign is a stream whose closing condition can be stated in one sentence when `compose` names the key — `v4.1 revision: closed when co-author feedback is applied`, `tts-v6-release: closed when v6 ships`. A key that cannot close within weeks is too large (a project or repository name is not a key); work that ends with one cycle is too small (join the stream it serves). Follow-up cycles name their predecessor with `--parent-cycle` so a round reads as one chain. Once the condition is met, the agent closes the stream with `artifact_producer.py campaign-close --reason`. Explicitly selecting that stream for a follow-up cycle reopens it. An owner's normal settlement may record that same close when its own final report already states the goal judgment explicitly — sealed cycles alone leave the goal judgment unset. Dozens of active keys signal unclosed or over-split streams, not an invitation to join the largest one.

### §6.5-anchors. Anchor Resolution

Every routed node's scope resolves against its sealed output base:
cycle-relative (under the current cycle's `artifacts/` directory, including the
flat design sections), artifact-root-relative (project analysis and spec:
relative to a fixed sub-path under the artifact root), or outside the artifact root (apply's real source target,
symbol tokens the compiler never substitutes). Standalone design anchors at
`designs/<name>/`; spec-owned design anchors at `spec/design/`; spec-owned
byproducts (research shards, review shards) anchor at `spec/_internal/`
(or `spec/<component>/_internal/` for a component spec). A parallel leg's
suffix (e.g. `-alternative`) may only appear as a subdirectory inside the
owning anchor, never by escaping it. A terminal `artifact:` path from a routed
node uses that same cycle output base only when the exact attempt, route, node,
and producer binding authorize the declared output; absolute and existing
artifact-root/worktree-relative handoffs retain their normal checks.

route lifecycle records live in a single hidden runtime location:
`<artifact-root>/.runtime/routes/<route_id>.json`, with the sole terminal
sidecar `<route_id>.outcome.json` beside it. A slug, capability, date, node, or
attempt suffix is not a valid new basename even inside the canonical directory.
`compile --output` outside that exact path is a typed rejection; omitting
`--output` defaults to it. Existing aliases in the canonical directory and
records in four legacy locations (root-level `*-route.json`, `routes/`,
`_routes/`, `.routes/`) remain readable and closeable so they are not stranded;
`status` reports them as `alias_basename` or location drift. Only new writes to
aliases and legacy locations are blocked.

`.runtime/` is the only bucket name for artifact-root-scoped runtime state.
Legacy `_runtime/` is recognized read-only and must never be freshly created.
File-based memory is a retired mechanism: the memory database is the sole
source of truth, and harness code must not create new `NOTES.md`, `memo.md`,
or `.claude/agent-memory/` inside an artifact root (existing files are left in
place, not deleted). cwd-scoped grounding state (`.route-grounding/` and
siblings) is not an artifact and is unaffected by this section.

### §6.6. Autopilot Intake Gate

Immediately after entry, if irreversible choices are genuinely under-specified, ask one structured round before production. This is semantic agent judgment, not a keyword or hard-hook classifier.

The round:

1. provides enumerated options for each question;
2. always permits free-form input or proceeding with a recommended default;
3. runs once at entry and never repeatedly;
4. covers only expensive-to-change choices such as stack, public API, deployment target, tone, or brand—not reversible implementation details—and opens with the purpose when the request leaves it out and it would change them (`roles/response-policy.md`, Ask when the outcome changes).

Question banks:

| Track | High-cost choices |
|---|---|
| Documents | Audience, length/page limit, paper/slide/prose form, tone, deadline and constraints |
| Research | Depth, citation/year cutoff, domain boundary, comparison priority, decision purpose |
| App spec | Stack, auth model, persistence, deployment target, core entities |
| Library/CLI spec | Public exports, semver policy, command/options, runtime/package manager, compatibility |
| Design | Visual direction, target device, design-system availability, brand constraints, standalone versus project output |

Code uses the bank for its spec mode. Skip automatically when adapter-native arguments already specify the choice, the user already said it, the work is explicitly throwaway, or a state file captures it on re-entry. `--no-clarify` exists only for draft and research.

If a non-blocking intake question receives no answer, proceed with the recommended default and report one line. Runtime adapters may provide a scheduled wake-up for a genuinely long wait, but ordinary unanswered intake does not pause the pipeline.

Draft Step 0 and research Step 1.5 are the existing track-specific instances. Spec, code, and design use this common gate.

## §7. Memory

Unified memory lives in `MEMORY.md` with §7 numbering preserved. That file is the single source.
# Route, resource, and report invariants

Dispatch depth applies to portable route ownership: a `solo` route's owner is dispatch depth 1
(its declared verification nodes, from `standard`, at dispatch depth 2),
a `team` route has a dispatch-depth-1 owner and at most dispatch-depth-2 nodes, and a
native or inline fallback keeps that logical value without becoming a registered
worker. Resource runners are detached processes with no dispatch depth, while
runtime-native subagents and Claude agent-team teammate sessions retain their own
runtime semantics. Review workers write isolated verdicts and map workers write
isolated shards; one owner performs canonical merges. Completion is route-hash,
node, exact attempt, execution-surface, and evidence bound, so a stale dispatch
row or a same-evidence retry with different attempt axes is not completion.

Lab full-run entry requires a current hash-bound smoke attestation. Reports with media use `capabilities/report-manifest.schema.json` as the shared report manifest: each audio sample has 1:1 waveform/spectrogram/playback media, hashes and visual evidence are bound, and the house audio parameters are 48 kHz with the full 0–24 kHz band. Its optional `bundle` block declares representation `format` separately from semantic `roles` (`canonical`/`summary`/`interactive`/`navigation`), one shared `title`, and one `primary_representation_id`: summary statistics bind to the primary plus every canonical/summary representation, media links bind to interactive ones, and equivalence is declared only through `bundle.equivalence_groups` with a shared title and declared ordered section identity — never inferred from filename, extension, or coexistence. A manifest without `bundle` is classified `legacy/unspecified` and keeps the version-1 both-outputs rule unchanged.

### Small-work daily journal

A new direct inline route and automatic turn records use the campaign's
`journals/YYYY-MM-DD.md`, without a cycle or a finish-evidence directory. The
exception is a direct route that delivers a requested result (`delivers:
deliverable`): it opens its own cycle, writes the report under that cycle's
`artifacts/`, and `finish` seals the cycle without a journal entry. A root not
yet opened is opened as delegated work opens it; a root that may not open keeps
the journal, and so does a route already journaling.
Existing cycle bindings retain their v1 lifecycle. Planned work, shared-spec
transactions, parent-cycle/workflow-group handoffs, scoped refine previews and dispatched work retain cycles. Journals can coexist with legacy payloads without activating or migrating their cycle cutover. A journal entry is an artifact
with opaque artifact/revision IDs; its immutable revision digest, rather than
the mutable day file, binds completion. Entries retain original session, turn,
time and offset, observed changes, checks and actual results. Saved does not
mean tests passed. Long evidence and corrections stay in that same file.
Result rows follow the single result-row table in `core/ARTIFACT_META.md` Journal
records; automatic records also keep native writes outside the work tree and the
artifact root as candidate rows.

Results stay at their project locations. Plans, reviews, preimages and history
stay in `.agent_reports`. Each entry records result locations and versions
(Git commit, verified copy/hash, or explicitly unknown). Common readers expose
`result_targets` beside `record_target`, with availability and recorded versions.
A correction records actor, source, time, reason and prior revision; manual file
drift is not a confirmed user correction. Historical completion remains bound
to its original revision while readers distinguish current evidence state.

`artifact-journal.py dry-run|apply|restore` consolidates only verified small,
closed direct/automatic cycles. It backs up the whole original and affected
metadata before cleanup. Live, ambiguous, unsupported or changed candidates are
preserved individually. Original session record locks precede producer admission
and journal locks; state locks are short. Restore resumes its existing operation,
uses staging identity as well as bytes, and changes only its own entries/keys.
The same apply or restore resumes a partial consolidation without manual state
edits. Restore can retain the verified original before retirement. Directory
publication reuses the common locked NFS fallback; unsupported directory fsync
uses checked filesystem sync, while data/space/permission errors remain partial.
Automatic candidates with an unknown saved writer protocol or ambiguous session owner are preserved. Busy record/finish locks skip only that candidate. No user project is migrated automatically. Request-folder sharing, legacy-root
aliases, shared revision deltas and Cairn integration are separate follow-ups.
