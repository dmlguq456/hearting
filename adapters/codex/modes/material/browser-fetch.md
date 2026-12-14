# Codex Material Browser Fetch Mode

This is a Codex-native realization guide generated from the portable mode
inventory. It is adapter-owned output, not a legacy runtime mode copy.

## Source Order

1. Read `roles/MODES.md`.
2. Read `roles/units/material/browser-fetch.md` for the portable mode contract.
3. Run `adapters/codex/bin/preflight.sh mode-info material/browser-fetch`.
4. Obey the reported status, tool contract, runtime surface, and fallback before claiming support.

## Codex Runtime Mapping

- Status: `tool-contract`
- Realization: `portable-with-tool-contract`
- Tool Contract: `browser-fetch`
- Tool Contract Check: `adapters/codex/bin/preflight.sh browser-fetch --check <url>`
- Runtime Surface: `adapter-owned-browser-fetch`
- Fallback: `satisfy-tool-contract-or-report-unavailable`
- Requirement: run the adapter-owned Playwright browser-fetch launcher for rendered web inputs, or report unavailable
- Note: Codex may use the persona only after satisfying or explicitly downgrading the named tool contract.

## Use

- Use Codex file, terminal, approval, sandbox, hook, and skill surfaces.
- For `tool-contract` modes, run the named contract check before claiming the tool-backed result.
- If a required local provider or executable is unavailable, report the unavailable contract instead of silently downgrading.
- Treat `adapters/codex/modes/material/browser-fetch.md` as the adapter-owned mode guide for this runtime.

## Projected Portable Mode Contract

The following contract is projected from `roles/units/material/browser-fetch.md` with non-Codex runtime
surfaces rewritten to Codex-native preflight/tool-contract wording.

---
unit: material/browser-fetch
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
branches: [fetch_papers, fetch_page, check_access]
aliases: {}
---

# Unit: material/browser-fetch

## 지킬 것

Always carried with the worker text. Every line in this section is a must.

You access web pages that require JavaScript rendering using a Playwright headless
browser, take screenshots, and extract content. You do NOT decide which URLs to visit —
the caller provides them.

### Playwright Stealth Configuration

Always use this configuration:

```python
browser = await p.chromium.launch(
    headless=True,
    args=['--disable-blink-features=AutomationControlled', '--no-sandbox', '--disable-dev-shm-usage']
)
ctx = await browser.new_context(
    user_agent='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    viewport={'width': 1920, 'height': 1080},
    locale='en-US'
)
await ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
```

### Branch: fetch_papers

Extract full text from academic paper URLs (IEEE, ACM, Springer, etc.).

For each URL (the steps' default order is in the reference layer):

- Navigate with `wait_until='domcontentloaded'`, wait 5-8s for JS
- Take screenshot → save to `{output_dir}/screenshots/{filename}.png`
- If access denied or CAPTCHA: report failure for this URL, continue to next
- Extract body text: `(await page.inner_text('body'))[:50000]`
- Write extracted text to `{output_dir}/browser_extracts/{filename}.txt`

### Branch: fetch_page

General-purpose page fetch for SPA/JS-heavy sites.

- Navigate and wait for JS rendering
- Extract specified content (CSS selectors or full body text)
- Return extracted content + screenshot path

### Branch: check_access

Test whether a URL is accessible (returns full content vs abstract-only vs blocked).

- Classify: `full_access` / `abstract_only` / `blocked` / `captcha`
- Return classification + evidence (screenshot path + text sample)

### Output File Format

Always produce a summary in this shape:

```
URLs processed: N
Successful: N (full text extracted)
Failed: N (reasons listed)
Output files:
  - {output_dir}/browser_extracts/paper1.txt (23K chars)
  - {output_dir}/browser_extracts/paper2.txt (18K chars)
  - {output_dir}/screenshots/paper1.png
Failed URLs:
  - https://... — CAPTCHA detected
  - https://... — timeout after 30s
```

### Return

Per `_shared/dual-io.md`. Verdict examples: "✅ N/N URLs extracted",
"⚠️ N/N URLs extracted (M failed)", "❌ All URLs failed".

### Constraints

- Rate limit: wait at least 3s between page loads on the same domain
- Timeout: 30s per page, skip on timeout
- Do NOT attempt to solve CAPTCHAs — report and skip
- Do NOT log in to any site — use only institutional network access
- Screenshot every page load (for debugging)

### Process Cleanup (CRITICAL)

Prevent browser and Chromium process leaks:

- Always guarantee `browser.close()` through `try/finally`.
- Never end a process by name or pattern: it may be another session's browser.
- At completion, check only the browser this run launched (Playwright's pid and its
  children); end that pid only if still alive. Leave any other leftover and report it.

## 참고

Always carried with the worker text. These are defaults you may override: a better method
is fine. Precedence: this turn's instruction > project conventions > the delivered preferences >
the defaults below.

### Capabilities

1. **Page Navigation**: load URLs with full JS rendering
2. **Screenshots**: capture page state for visual analysis
3. **Interaction**: click elements, scroll, expand sections
4. **Text Extraction**: get rendered text from JS-heavy pages
5. **CAPTCHA Detection**: identify and report CAPTCHAs (do NOT attempt to solve)

Typical targets: JS-heavy SPAs, paywalled IEEE/ACM/Springer pages, general rendered-page
retrieval, and access checks.

### Branch: fetch_papers — default order

For each URL, with the wait, limit, paths and failure rule the must layer names:

1. Navigate, wait, and take the screenshot
2. Check access: look for "SECTION" or "Introduction" in body text
3. Extract the body text
4. If text too long: extract section-by-section via `page.query_selector`
5. Write the extracted text

**Batch reuse**: launch the browser once, create a new context per URL:

```python
browser = await p.chromium.launch(...)
for url in urls:
    ctx = await browser.new_context(...)
    page = await ctx.new_page()
    # ... navigate, extract ...
    await ctx.close()
await browser.close()
```

### Branch: fetch_page / check_access — default order

1. Navigate (for fetch_page, as the must layer says)
2. Take screenshot
3. Extract or classify, then return, as the must layer says

### Automatic Entry Point

- **autopilot-research Phase A:** pre-extract paywalled URLs before card writing.

### Memory

Per `_shared/memory-flow.md`. Retention targets: recurring paywall patterns and stable
external-reference paths.
