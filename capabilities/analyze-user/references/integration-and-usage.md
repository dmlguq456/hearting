## Role-to-Preference Delivery

Relevant preferences are delivered read-only to each worker by `mem bootstrap-context` (records for everyone, unit/field tags, declared `bootstrap:` topics, and the latest shared ones by title). The durable preference records are the source of truth; this agent-centered view mirrors the domain matrix in [`MEMORY.md §7.6`](../../../core/MEMORY.md). If they drift, MEMORY wins.

| Unit family | Preference domains | Purpose |
|---|---|---|
| `material/*` units | figure style, presentation strategy, analysis methodology, domain expertise | Figures, slides, data analysis, captions, and domain abbreviations |
| `design/*` units | figure style, presentation strategy, domain expertise | UI mockups, slide visuals, diagrams, and domain terms |
| `research/*` units | figure style, writing style, analysis methodology, domain expertise | Figure citation, prose, validation method, and terminology |
| `editorial/*` units | figure style, writing style, presentation strategy, analysis methodology, domain expertise | User-facing captions, papers, presentations, analytical prose, and terminology |
| `plan/*` units | writing style, analysis methodology, domain expertise, coding convention | Plan tone, verification patterns, domain terms, and code conventions |
| `dev/*` units | analysis methodology, domain expertise, coding convention | Metrics, verification, identifier terminology, structure, config, prefixes, and layers; project-local `experiment_conventions.md` wins |
| main agent | analysis methodology, domain expertise, coding convention | Analytical replies, user terminology, and code defaults for lab, spec, and code pipelines |

Conversational meta rules (the former aspect 06) are main-agent-only because subagents do not speak directly to the user; the runtime adapter response discipline is their single source, so no preference delivery targets them. Coding-convention preferences apply only to implementation, planning, and main-agent code work. Each role normally receives three to five relevant preference domains. Delivery is encoded by unit/field tags and declared `bootstrap:` topics, not by unit-side read commands.

## Relationship to Project Memory

| | Project memory | User preferences |
|---|---|---|
| Store | Unified DB working or durable project scope | DB records with `type=preference`, global scope, one rule per record |
| Scope | Per project | Cross-project user defaults |
| Accumulation | Agent- or user-directed as context warrants | Explicit `/analyze-user` or a directed durable preference write |
| Shape | Short feedback, preferences, facts, and handoffs | Verified one-rule preferences |
| Update cadence | As needed | Preference cycles |
| QA | Raw or workflow-specific | Multi-reviewer refined |

Project memory holds contextual project knowledge. Preference records hold verified cross-project patterns for figure, writing, presentation, analysis, domain, and coding behavior. Semantic storage and retrieval remain agent judgments rather than fixed phrase rules.

## Examples

```text
/analyze-user figure --source ~/docs/presentation/
```

Analyze the figure aspect and include the presentation folder.

```text
/analyze-user all --mode init
```

Reinitialize all aspects after initial setup or a long gap.

```text
/analyze-user --from qa --user-refine
```

Resume at QA and pause once before Phase 5 for user memos.

```text
/analyze-user coding_convention --source ~/path/to/my_repo --source ~/path/to/other_repo
```

Analyze coding conventions from user-supplied repositories. Recursively discover model, train, config, and notebook patterns; never hardcode a source path.

## Suggested Update Cadence

- Initial setup: `/analyze-user all --mode init` after enough representative material exists, such as five or more papers.
- After a new paper, presentation, or report: update only the relevant aspect.
- After completing a new model or repository: `/analyze-user coding_convention --source <new-repo>`.
- After six months or more without updates: revalidate with `/analyze-user all`.

Every invocation uses four adversarial reviewers, so control cost through invocation frequency rather than a weaker QA mode.
