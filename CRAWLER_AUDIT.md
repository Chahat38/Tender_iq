# Crawler Architecture Audit (Phase 1)

Date: 2026-12-11
Repository: `C:\Users\KLH\Documents\Default Project\Tender_iq`
Branch: `main`
Scope: read-only inspection. No production code, database model, API,
frontend, or test was changed to produce this document.

> **Status note (2026-12-12):** this is a phase-1 snapshot. Crawlee is
> now implemented as an opt-in scheduler in `collector/crawl/`, and it
> runs one child process per source. `CRAWLER_LIVE_VALIDATION.md`
> sections 5a-5b describe the current runner and its hardening. Every
> "not present" / "no Crawlee" statement below refers to the audit
> date, not to the current tree.

> The request for this upgrade ended mid-sentence at
> “without first evaluating the available options and asking for …”.
> The missing instruction is listed under **Open questions**. Nothing
> below commits the project to a library or a model.

---

## 1. Executive summary

The existing collector is **not a blank slate**. It already has a
working, compliance-gated, heavily tested pipeline:

- 13 registered source adapters, plus 1 offline-only parser (UNDP).
- `requests` + a custom `PoliteClient` (robots.txt, delay, retries).
- BeautifulSoup 4.15 + lxml 6.1.3 in 12 adapters; one JSON API adapter.
- SQLite storage with an optional Postgres/Supabase backend.
- Content-addressed PDF/DOCX storage and page-level text extraction.
- Deterministic field extraction and classification, with an optional
  LLM assist that always falls back.
- 664 offline tests passing in about two minutes; 36 network/Postgres
  tests are deselected by default.

The requested libraries are at very different levels of maturity here:

| Library | Current state | Real gap |
| --- | --- | --- |
| BeautifulSoup | **Already integrated** (12 adapters) | None; only optional shared helpers |
| HTTPX | Declared in `collector/requirements.txt`, **not imported anywhere** | Dead dependency; migration is optional |
| Crawlee | **Not present** | No queue/scheduler/concurrency layer |
| Playwright | **Not present** | Only a Chrome `--dump-dom` fallback in one adapter |
| PyMuPDF | **Not present** | `pypdf` + optional OCR already works |

The highest-value change is **orchestration (Crawlee)**, not parsing.
Parsing is already solved. The riskiest change is **replacing the HTTP
transport (HTTPX)** because robots handling, retry semantics, and tests
are built around `requests`. The biggest licensing question is
**PyMuPDF (AGPL-3.0 or commercial)**.

---

## 2. Current working-tree state (must be preserved)

`git status` shows substantial uncommitted work:

- 24 modified files, including `collector/api.py`, `collector/storage.py`,
  `collector/storage_postgres.py`, `collector/documents.py`,
  `collector/taxonomy.py`, the filter UI, and their tests.
- New untracked modules: `collector/extract.py`, `collector/filters.py`,
  `scripts/crawl_details.py`, `scripts/eval_sector.py`,
  `scripts/export_sector_corrections.py`, `scripts/report_documents.py`,
  migrations `004` and `005`, and a large `var/` scratch directory.

**Rule for later phases:** build on this state. Do not reset, stash,
rebase, rewrite, or reformat these files. Any integration must be
additive and independently reversible.

---

## 3. Pipeline as it exists today

```
main.py
  └─ ops.run_source()
       ├─ compliance.enforce_compliance()      # loud refusal, before network
       ├─ registry.register_source()           # compliance facts on source row
       └─ adapter.run(storage, enrich_details=...)
            ├─ fetch_listings(since)           # raw listings
            ├─ normalize(raw)                  # NormalizedOpportunity
            ├─ extract_documents(raw)          # absolute document URLs
            ├─ optional detail enrichment      # per-listing, isolated failures
            ├─ taxonomy.enrich_taxonomy()      # city/province/sector/department
            └─ storage.upsert_opportunity()    # change history, raw payload

after collection:
  dedup.run() → ai.run_analysis()/run_matching() → alerts.run()
  documents.download_documents() → extract.extract_from_document_row()
```

Key properties already enforced:

- One adapter class per source; one shared `NormalizedOpportunity` model.
- Missing data stays `None`; adapters are explicitly forbidden to guess.
- Per-listing failures are isolated; one bad row never stops a run.
- `source_url` is written once on insert and never overwritten.
- LLM failure always falls back to deterministic analysis.

---

## 4. Adapter inventory

| Adapter | Parsing | Pagination | Detail pages | Notes |
| --- | --- | --- | --- | --- |
| `ppra_epms` | BeautifulSoup/lxml | 4 tender types × paginated table (cap 200) | Yes | Layout changed in 2026-10; adapter supports old and new table shapes |
| `kppra_active_tenders` | BeautifulSoup/lxml | Paged listing | No | Server-rendered |
| `epads` | BeautifulSoup/lxml | Paged listing | No | Server-rendered |
| `ajk_ppra` | BeautifulSoup/lxml | Paged table | No | Server-rendered |
| `gb_ppra` | BeautifulSoup/lxml | Paged cards | No | Server-rendered |
| `pakrail` | BeautifulSoup/lxml | Archive/pager | No | ASP.NET-style page |
| `pia` | BeautifulSoup/lxml | Single table | No | No pagination |
| `sindh_sppra` | BeautifulSoup/lxml | Paged table | No | Server-rendered |
| `punjab_eproc` | BeautifulSoup/lxml + Chrome fallback | ASP.NET postback pager | No | Chrome only after a polite fetch fails |
| `ptcl` | BeautifulSoup/lxml | Accordion | Yes | Direct PDFs |
| `ndma` | BeautifulSoup/lxml | `?page=N` cards | No | Direct PDFs |
| `pof` | BeautifulSoup/lxml | Via PPRA EPMS | Yes | Own site is Cloudflare-challenged; deliberately not fetched |
| `world_bank` | JSON API | 3 × 100 newest rows | No | Official public API |
| `undp` | BeautifulSoup/lxml | Single table | No | **Deliberately not registered** (robots `Disallow: /`) |

The only browser automation today is
`collector/adapters/punjab_eproc.py::chrome_fetch_fallback`, which runs
`chrome --headless=new --dump-dom` as a subprocess. It is a fallback,
not the primary transport, and it keeps the same polite URL policy.

---

## 5. Findings by concern

### 5.1 HTTP transport — `collector/http_client.py`

Strengths:

- Every listing and document request goes through `PoliteClient`.
- robots.txt is cached per origin and **fails closed**: if robots cannot
  be fetched, the URL is refused (`RobotsUnavailableError`).
- 2.5 s default delay, 20 s timeout, 3 attempts, exponential backoff.
- TLS errors are not retried (treated as configuration, not flakiness).
- Identifying User-Agent from `CONTACT_EMAIL`.
- `robots_allowed()` distinguishes explicit `Disallow` (`False`) from an
  unfetchable policy (`None`), which the compliance layer records.

Gaps:

- Synchronous only; no per-host concurrency control beyond the global
  sleep. This is fine for politeness but limits throughput.
- `httpx==0.28.1` is pinned in `collector/requirements.txt` but never
  imported. It adds install weight for no behaviour.
- Retry/backoff logic is bespoke and coupled to
  `requests.exceptions.*`; replacing the transport is not a drop-in.
- No persistent retry queue: a transient failure is reported and the
  run moves on.

### 5.2 HTML parsing — BeautifulSoup

- `bs4==4.15.0` and `lxml==6.1.3` are already pinned.
- Parsers are defensive: unexpected table headers raise instead of
  guessing column positions (e.g. `ppra_epms`).
- Selectors are source-specific and covered by fixtures.
- There is duplication in small helpers (`_clean`, date parsing), but it
  is not causing failures. Refactoring it is optional and should not be
  mixed with a crawler upgrade.

**Verdict:** BeautifulSoup is already integrated. Introducing it again
would be a no-op. A shared `parsing.py` facade is a possible later
clean-up, behind tests, not a migration.

### 5.3 Orchestration — no Crawlee

Today:

- `main.py` is a synchronous CLI with one adapter per invocation.
- `collect.yml` loops adapters sequentially, one GitHub Actions job,
  180-minute timeout.
- No request queue, no deduplicated URL frontier, no per-domain
  scheduler, no resumable run state, no built-in concurrency limits.
- Detail enrichment is capped (`--enrich-limit 25` in CI, `300` in
  `scripts/crawl_details.py`) to stay inside the timeout.
- Documents are capped at 100 per daily run in CI.

This is where Crawlee fits. However, Crawlee's crawlers
(`BeautifulSoupCrawler`, `PlaywrightCrawler`) would duplicate the
existing adapter logic if adopted wholesale. The low-risk use is
**Crawlee as a queue/scheduler around existing adapters**, not as a
replacement parser.

### 5.4 Dynamic pages — no Playwright

- Only `punjab_eproc` needs a browser, and only because Python's TLS
  stack fails there.
- Chrome is installed explicitly in `collect.yml`.
- There is no JavaScript-heavy source currently registered that would
  justify a browser-first crawler.
- Playwright would add browser binaries (~300 MB), a new async runtime,
  and a second fetch path to audit for robots compliance.

**Verdict:** Playwright is justified only if a real source needs JS
rendering or if it replaces the Chrome subprocess with a better-tested
path. It should not be added “because it is on the list”.

### 5.5 PDF and OCR — `collector/documents.py`

Current design:

- Content-addressed storage by SHA-256; identical bytes share one copy.
- 25 MB per-document cap; 200 k characters of extracted text.
- `pypdf==5.1.0` reads page by page.
- A page with fewer than 40 characters is treated as scanned and passed
  to OCR.
- OCR is optional: `pdf2image` (Poppler) + `pytesseract` (Tesseract,
  `eng+urd`) at 300 dpi.
- Each page keeps number, text, method (`text`/`ocr`) and confidence.
- Corrupt/encrypted PDFs are marked failed; raw bytes are kept.

Gaps / decision points:

- PyMuPDF can extract text faster and more robustly, and can rasterise
  pages without Poppler (`page.get_pixmap`), simplifying the OCR install.
- **PyMuPDF is AGPL-3.0 or commercially licensed.** This is a legal
  decision, not just a technical one. It must be approved before use.
- A dual-engine approach (pypdf default, PyMuPDF opt-in) allows output
  comparison on fixtures before any switch.

### 5.6 Reference numbers and extracted fields

- `NormalizedOpportunity.reference_number` is `str | None`; the database
  column is text. No numeric coercion was found.
- `collector/extract.py` explicitly keeps the full buyer reference,
  “never digits only”, with page/sentence/method/confidence provenance.
- Any new pipeline must preserve strings exactly (leading zeros, slashes,
  hyphens, suffixes) and must not “clean” them into integers.

### 5.7 Classification and AI readiness

- `collector/taxonomy.py` is deterministic, closed-vocabulary geography
  and sector inference; it never overwrites adapter values.
- `collector/ai.py` has a deterministic keyword classifier and optional
  OpenAI-compatible LLM analysis, with JSON journaling and fallback.
- `scripts/eval_sector.py` supports a labelled CSV or a 60-title demo
  table; `scripts/export_sector_corrections.py` exports user corrections.
- There is no evidence yet of a large, representative labelled set for
  measuring accuracy, and no stated model-selection policy (hosted vs
  local, cost, privacy, Urdu support).

**Verdict:** the AI layer is already “AI-ready” structurally. What is
missing is an evaluation protocol and an explicit model decision.

### 5.8 Tests and CI

- 38 test files; `pytest` default run: **664 passed, 36 deselected**
  (network/postgres) in ~115 s.
- CI runs ruff, `compileall`, SQL migration validation, and offline
  pytest; a separate job runs Postgres/RLS tests.
- The collect workflow installs Chrome and runs every adapter
  sequentially with per-adapter logs and artifacts.
- Fixtures: 24 saved source payloads.

Any phase must keep the default suite green and add focused tests for
new code paths. Network and Postgres tests remain opt-in.

### 5.9 Dependency surface

- `collector/requirements.txt` is the full dev/collector set.
- Root `requirements.txt` is the small Vercel serverless subset
  (`fastapi`, `pydantic`, `psycopg`, `requests`).
- Crawlee/Playwright/PyMuPDF must **not** leak into the serverless
  bundle. They belong in optional extras or collector-only
  requirements, and the API must keep working without them.
- `httpx` is currently in the collector set but unused.

---

## 6. Fit analysis for the requested libraries

### BeautifulSoup — keep

Already the parsing backbone. No migration. Optional later: shared
helpers only if a test proves they reduce duplication without changing
selectors.

### HTTPX — selective, not a rewrite

Good uses:

- New async code paths, if Crawlee is adopted with async handlers.
- A small transport facade that keeps `PoliteClient` semantics
  (robots, delay, retries) while allowing an async implementation.
- Health checks or parallel metadata calls.

Bad use:

- Swapping `requests.Session` under `PoliteClient` in one step. The
  retry/exception matrix, robots fetcher, injected sessions, and tests
  are all `requests`-specific. A big-bang swap adds risk with no direct
  user-visible benefit.

### Crawlee — highest-value addition

Recommended scope:

- A new optional orchestration module (for example
  `collector/crawl/`) that wraps **existing** adapters.
- Use a request queue/frontier for detail pages and documents.
- Per-domain concurrency of 1; preserve the existing delay and robots
  gate.
- Persist run state so a timeout resumes instead of restarting.
- Keep `main.py` and `ops.run_source()` as the public entry points.

Avoid:

- Rewriting adapters as Crawlee `BeautifulSoupCrawler` handlers in one
  pass.
- Letting Crawlee own robots.txt or retries unless the existing
  `PoliteClient` policy is reimplemented and tested.
- Adding Crawlee to the Vercel runtime.

### Playwright — opt-in renderer

Recommended scope:

- Replace `chrome_fetch_fallback` with a Playwright renderer for
  `punjab_eproc`, selected by config, only after a polite direct fetch
  fails.
- Or use it for a future source that genuinely requires JS.
- Keep the same robots check before rendering; never bypass a challenge,
  CAPTCHA, login, or paywall.

Avoid:

- Browser-first crawling of every source.
- Installing browsers in the API bundle.
- Silent fallbacks that mask a blocked source.

### PyMuPDF — optional PDF engine, licence first

Recommended scope:

- Add a `PdfEngine` interface with `pypdf` as the default and PyMuPDF as
  an opt-in engine.
- Use PyMuPDF for faster text extraction and page rasterisation for OCR
  (removes the Poppler dependency on that path).
- Compare text/page counts/OCR results on existing fixtures before
  changing the default.
- Keep the AGPL decision explicit. If AGPL is unacceptable, stay on
  `pypdf` or evaluate a permissively licensed alternative (for example
  PDFium bindings).

---

## 7. Proposed incremental phases

These are proposals, not commitments. Each phase must leave the default
test suite green and the public API/DB/frontend unchanged.

| Phase | Change | Risk | Gate |
| --- | --- | --- | --- |
| 1 | This audit | None | Review + approval |
| 2 | Dependency/config scaffolding: optional extras, feature flags, no behaviour change | Low | Existing tests |
| 3 | HTTPX transport facade (optional, async-capable) while `PoliteClient` remains the policy owner | Medium | Robots/retry/backoff tests |
| 4 | Crawlee queue/scheduler around existing adapters; persisted run state; per-domain concurrency 1 | Medium | Adapter fixtures + run-resume test |
| 5 | Playwright renderer for `punjab_eproc` (and future JS sources), opt-in | Medium | Fixture parity + robots tests |
| 6 | Bounded deep crawling for detail pages/documents with resume and caps | Medium | Idempotency + no-duplicate tests |
| 7 | PyMuPDF dual engine behind a flag; OCR rasterisation comparison | Medium/Legal | Extraction parity + licence approval |
| 8 | AI evaluation: labelled set, model options, cost/privacy/Urdu review, explicit selection | Medium | Measured accuracy, no silent model swap |

Recommended order if the goal is reliability first:
**2 → 4 → 3 → 5 → 6 → 7 → 8**.
If the goal is document quality first: **2 → 7 → 4 → 3 → 5 → 6 → 8**.

---

## 8. Guardrails for every later phase

- Do not rewrite working adapters or delete fixtures.
- Do not change `NormalizedOpportunity` fields or the Postgres contract
  without a migration and API review.
- Do not change frontend behaviour as part of the crawler work.
- Do not add CAPTCHA/auth/paywall bypass, stealth plugins, or
  challenge-solving.
- Do not claim a source is fixed without a live or fixture-backed test.
- Do not commit or push without explicit permission.
- Keep new dependencies out of the Vercel serverless bundle.
- Preserve `reference_number` as a string, always.
- Add tests before switching a default engine or transport.

---

## 9. Open questions (blocking decisions)

1. **Complete the cut-off instruction.** The request ended at
   “without first evaluating the available options and asking for …”.
   What should be evaluated and approved first: dependency installation,
   library choice, AI model choice, or all three?
2. **Priority.** Which phase matters most now: orchestration (Crawlee),
   dynamic rendering (Playwright), document quality (PyMuPDF), transport
   (HTTPX), or AI classification?
3. **PyMuPDF licence.** Is AGPL-3.0 acceptable for this project, or must
   we stay with permissive licences (`pypdf`, PDFium)?
4. **Runtime target.** Is production Postgres/Supabase the primary
   target, or the committed SQLite snapshot? This affects concurrency
   and run-state design.
5. **Heavy dependencies.** Is it acceptable to install Playwright
   browsers and Crawlee in GitHub Actions? Any runner size/time limits
   beyond the current 180-minute job?
6. **AI options.** Before selecting a model: hosted vs local, budget,
   data-residency/privacy, English/Urdu quality, and whether LLM output
   may ever become the default classification.
7. **Definition of done.** For each phase, what is the acceptance test:
   fixture parity, live smoke run, accuracy threshold, or all three?

---

## 10. Recommended immediate next step

Review this audit and answer questions 1–3. Then Phase 2 can add
optional dependency scaffolding and feature flags with **zero behaviour
change**, followed by a single, isolated Crawlee orchestration spike
behind a flag. No adapter rewrite is required to start.
