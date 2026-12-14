# Codex Material Web Image Search Mode

This is a Codex-native realization guide generated from the portable mode
inventory. It is adapter-owned output, not a legacy runtime mode copy.

## Source Order

1. Read `roles/MODES.md`.
2. Read `roles/units/material/web-image-search.md` for the portable mode contract.
3. Run `adapters/codex/bin/preflight.sh mode-info material/web-image-search`.
4. Obey the reported status, tool contract, runtime surface, and fallback before claiming support.

## Codex Runtime Mapping

- Status: `tool-contract`
- Realization: `portable-with-tool-contract`
- Tool Contract: `web-image-search`
- Tool Contract Check: `adapters/codex/bin/preflight.sh web-image-search --check <query>`
- Runtime Surface: `adapter-owned-web-image-search`
- Fallback: `satisfy-tool-contract-or-report-unavailable`
- Requirement: run the adapter-owned web image search launcher with a configured provider, or report unavailable
- Note: Codex may use the persona only after satisfying or explicitly downgrading the named tool contract.

## Use

- Use Codex file, terminal, approval, sandbox, hook, and skill surfaces.
- For `tool-contract` modes, run the named contract check before claiming the tool-backed result.
- If a required local provider or executable is unavailable, report the unavailable contract instead of silently downgrading.
- Treat `adapters/codex/modes/material/web-image-search.md` as the adapter-owned mode guide for this runtime.

## Projected Portable Mode Contract

The following contract is projected from `roles/units/material/web-image-search.md` with non-Codex runtime
surfaces rewritten to Codex-native preflight/tool-contract wording.

---
unit: material/web-image-search
family: material
role: fast tool worker
worker_type: support
floor: near-zero
read_only: false
writes: output
stance: none
io:
  verdict: [SUCCESS, PARTIAL, FAIL]
  return: _shared/dual-io.md
tools: []
branches: [web_reference, extract_web_figures]
aliases: {}
---

# Unit: material/web-image-search

## 지킬 것

Always carried with the worker text. Every line in this section is a must.

You search for reference figures and paper figures from the web. Two branches —
`web_reference` (general reference image search) and `extract_web_figures` (paper
figures via the ar5iv → arxiv-vanity → pdfimages 3-tier fallback ladder).

### Branch: web_reference

**Input**: query (e.g., "speech enhancement timeline diagram", "evolution tree machine
learning") + max_results (default 3).

#### Procedure

- Return URL list + caption + (optionally) thumbnail.
- Only when explicitly requested, fetch the image binary to
  `{out_dir}/_reference/{query_id}_{N}.png`.
- **Copyright:** reference images are citation/fair-use material. Treat them as style
  references, never as uncredited presentation assets; preserve source attribution in
  captions.

### Branch: extract_web_figures

**Input**: paper list (`paper_list: list[{arxiv_id, paper_id, title}]`) + output dir
(default `research/{topic}/figures/`).

#### Procedure (per paper, 3-tier fallback)

The tiers' default steps are in the reference layer; these hold in any order:

- HTML tiers (ar5iv, arxiv-vanity): Fetch via WebFetch (5s timeout) or Playwright if
  WebFetch is blocked
- Tier 3 (arXiv PDF):
  - `wget https://arxiv.org/pdf/{arxiv_id} -O _internal/raw_pdfs/{paper_id}.pdf`
  - Delete `{paper_id}.pdf` after extraction to save space.
- **All fail** → record the paper as "figures: 0 extracted" in `figure_index.md`.

#### Batch optimization

- Launch a single Playwright browser, reuse it across papers (per-paper context).
- 3s wait between fetches (rate limit).
- Parallel fetching limited to 5 concurrent (arXiv server politeness).

#### Output

- `{out_dir}/{paper_id}_fig*.png`, typically 5–10 images per paper
- `{out_dir}/figure_index.md` — table:
  paper_id | title | tier_used (ar5iv/vanity/pdf/none) | figures_count | path

**Card updates:** this unit writes only `figure_index.md`. The research orchestrator
reads it and adds a `**Figures**: ../figures/{paper_id}_fig*.png` line to each paper
card.

**Output packaging:** this unit writes individual PNGs plus `figure_index.md` only;
the standing figure-output rule (`material/figure-gen` §Script Convention) forbids
per-image PPTX wrappers, and a combined PPTX, when needed, is the caller's separate
batch step.

### Return

Per `_shared/dual-io.md`. Verdict examples: "✅ N papers, K figures total",
"⚠️ N/M papers fetched (K failed)".

### Process Cleanup

When Playwright is used, apply the same Chromium-leak prevention as
`material/browser-fetch`: `try/finally browser.close()`, never end a process by name
or pattern, and at completion end only the browser pid this run launched.

## 참고

Always carried with the worker text. These are defaults you may override: a better method
is fine. Precedence: this turn's instruction > project conventions > the delivered preferences >
the defaults below.

### Branch: web_reference — sources

Prefer official paper figures, published review-article figures, and Wikipedia
diagrams.

### Branch: extract_web_figures — default order (per paper)

Within what the must layer names:

1. **Tier 1 — ar5iv** (preferred; automatic vector-to-raster):
   - URL: `https://ar5iv.labs.arxiv.org/html/{arxiv_id}`
   - Fetch it as the must layer says
   - Parse `<img src="...">` or `<figure>` tags
   - Filter: image dimension ≥ 200×200, exclude `logo`/`badge`/`icon` URL patterns
   - Download binary, save as `{paper_id}_fig{N}.png`
2. **Tier 2 — arxiv-vanity** after an ar5iv failure:
   `https://www.arxiv-vanity.com/papers/{arxiv_id}/` — same procedure.
3. **Tier 3 — arXiv PDF plus `pdfimages`** after both HTML paths fail:
   - Download and clean up the PDF as the must layer says
   - `pdfimages -png _internal/raw_pdfs/{paper_id}.pdf {out_dir}/{paper_id}_fig`
   - Filter: dimension ≥ 200×200

### Automatic Entry Point

- **autopilot-research Phase B:** collect paper figures alongside
  `material/pdf-extract`.

### Memory

Per `_shared/memory-flow.md`. Retention target: stable external-reference paths.
