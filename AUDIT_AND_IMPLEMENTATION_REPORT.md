# Tender Scout AI — Backend Audit and Temporary Research Implementation

Repository: `https://github.com/Chahat38/Tender_iq.git`
Branch inspected and modified: `feature/frontend-links`
HEAD at start: `a300948488634449262d8f72f3d14644f6cbc7e6`
Date: 2026-12-17

No commit, push, merge, branch switch, production database write, or Vercel production deploy was performed. The frontend branch preview remains the previously verified URL. The only frontend changes are additive status/progress/cancellation displays inside the existing AI panel; there was no redesign or frontend deployment.

---

## A. Repository audit

### Git state

- Current branch: `feature/frontend-links`, tracking `origin/feature/frontend-links`.
- HEAD: `a300948` (`feat: add per-tender document RAG, embeddings and per-user chat history`).
- `main` at local `6f40ead`, remote `7588973`; not touched.
- Work from the earlier approved Steps 1 and 2 was still uncommitted at the start of this pass: lifecycle schema/storage, EPADS detail discovery, processing worker, worker CLI, fixtures, and their tests.
- All pre-existing uncommitted work was preserved. New work was added on the same branch without resetting or overwriting anything.

### Existing architecture verified

- Python FastAPI collector/API with SQLite default and a Postgres storage mirror.
- React 19/Vite/TypeScript/Tailwind frontend, already complete for the analysed workflows.
- 13 registered source adapters, with PPRA EPMS and EPADS as priority sources.
- `PoliteClient` robots/delay/retry gate, plus content-addressed document storage used by the collector.
- On-demand analysis already existed: `discover -> fetch -> extract -> evidence-checked fields -> chunks/embeddings -> chat`.
- API routes already existed: start analysis, status, documents, chat, plus the older `/ai/analyze/{id}` deterministic endpoint.
- Gemini/OpenAI-compatible plain-HTTP providers, embedding provider, BM25 + embedding hybrid retrieval, verified citations, and per-user chat history already existed.

### Completed features confirmed

- Preserve-upsert document sync and normalized document URLs from earlier work.
- Round-robin priority queue and lifecycle columns from Step 1.
- EPADS embedded-viewer/PDF discovery and memory-only processing worker from Step 2.
- Evidence quotes are checked against the exact document and page before reaching the UI.
- Chat refuses to answer when retrieval finds no evidence or no verified citation.

### Previously incomplete features

- No real research loop: the old pipeline read the stored page and its links, but did not let a model request pages or evidence through tools.
- Relevance was URL-pattern based, with no explicit filtering of unrelated navigation or pages.
- Extracted page text, `page_texts`, RAG chunks and embeddings were written into SQLite/Supabase permanently, contrary to the temporary-only requirement.
- No research session id, expiry, inactivity refresh, or explicit cleanup endpoint.
- No DNS/private-IP validation on real fetches; only host-family string checks existed.
- No content-hash deduplication inside one analysis run.

---

## B. Existing API contracts

Reused, not replaced:

- `POST /opportunities/{id}/analysis` — 202, starts one background job.
- `GET /opportunities/{id}/analysis/run` — status, stage, summary, fields, notes, documents.
- `GET /opportunities/{id}/documents` — document metadata and extraction state.
- `POST /opportunities/{id}/chat` — question, citations, retrieved evidence, history.
- `POST /ai/analyze/{id}` — legacy deterministic analysis, unchanged.

Additive changes:

- `GET .../analysis/run` now also returns `session_id`, `session_expires_at`, and `research` progress (`pages_discovered`, `documents_discovered`, `documents_processed`, `tables_extracted`, `tool_calls`, `errors`, `warnings`).
- New `POST /opportunities/{id}/analysis/cleanup` deletes the active temporary session immediately and marks the analysis row expired.
- New `POST /opportunities/{id}/analysis/cancel` requests cooperative cancellation at safe research checkpoints; queued jobs are removed immediately.
- The start response still returns `opportunity_id`, `status`, `started`; no frontend contract was broken. Session id is exposed on the status endpoint once the worker creates it.

Feature flag and token behaviour are unchanged: all new routes stay behind `TENDERSCOUT_ANALYSIS_ENABLED` and the existing optional shared token.

---

## C. Database schema and migration status

- Existing migrations: `001`–`009`. Migration `009` is the earlier lifecycle/priority-queue change.
- New migration: `supabase/migrations/010_temporary_research_sessions.sql`, additive only.
  - Adds `research_session_id`, `research_expires_at`, `research_progress` to `tender_analyses`.
  - Adds a partial index on `research_session_id`.
  - Adds **no** text, chunk, or embedding columns.
- SQLite self-heals the same columns through `_COLUMN_MIGRATIONS`; new databases get them in `_SCHEMA`.
- `Storage.upsert_tender_analysis()` and the Postgres mirror accept the three new optional fields.
- Postgres runtime was **not** verified: `TEST_DATABASE_URL` is not configured in this environment. The SQL and mirrored methods are present but live execution remains unverified.
- Legacy rows written by migrations `006`–`008` still contain extracted text/chunks. They were deliberately not deleted: cleanup would be destructive and outside the approved scope. New API analyses no longer add to them.

---

## D. Backend changes

### New modules

- `collector/analysis/session.py` — file-backed ephemeral sessions with TTL, inactivity refresh, strict opportunity isolation, cleanup, and a process-shared default manager. Files live under `var/analysis_sessions` by default, never in Supabase.
- `collector/analysis/relevance.py` — procurement-term scoring, relevant same-source page discovery, and document prioritisation. Drops login/social/navigation noise.
- `collector/analysis/errors.py` — explicit `AnalysisCancelled` control-flow exception shared by jobs, pipeline, and research.
- `collector/analysis/render.py` — optional headless-Chromium rendering only when Playwright is already installed; otherwise returns an explicit `unavailable` result. It never installs a dependency and never silently skips a page.
- `collector/analysis/research.py` — controlled tool-calling agent: `inspect_source`, `fetch_page`, `render_page`, `read_document`, `search_evidence`, `finish`. Every tool result comes from a real fetched page/document. Bounded by configured page/document/step budgets, with cooperative cancellation checks and warning propagation.

### Modified modules

- `collector/analysis/config.py` — adds session TTL, research steps/pages, DNS check, and research-agent switches.
- `collector/analysis/providers.py` — adds `ask_tools()` for Gemini function calling and OpenAI-compatible tool calls; adds bounded retries for rate limits and transient 5xx/timeouts; key redaction is preserved.
- `collector/analysis/embeddings.py` — uses the same bounded retry path for Gemini and OpenAI-compatible embedding requests.
- `collector/analysis/extract.py` — PDF page caps, XLSX sheet caps, and HTML character caps now add explicit warnings instead of truncating silently.
- `collector/analysis/jobs.py` — queued jobs can be removed immediately; running jobs receive a `threading.Event` and stop at safe checkpoints. Cancellation is recorded as `status="cancelled"`.
- `collector/analysis/pipeline.py` — wires research, temporary sessions, deduplication, progress, session-aware chat, expiry messaging, extraction warnings, and cancellation checkpoints. The legacy database-writing path is retained only for direct offline callers/tests.
- `collector/analysis/fetch_docs.py` — adds scheme/credential/private-IP/DNS validation and applies it to documents and redirects.
- `collector/analysis/discover.py` — validates the source URL and retains fetched HTML for the relevance pass.
- `collector/analysis/store.py`, `storage.py`, `storage_postgres.py`, `api.py` — session metadata and API integration as described above.
- `frontend/src/types.ts`, `frontend/src/api.ts`, `frontend/src/components/AiAssistPanel.tsx` — additive progress, expiry, cancellation, and extraction-warning display; no redesign and no change to the start-analysis request contract.
- `.env.example` — documents the new session, research, and SSRF variables.

### Reused existing modules

`PoliteClient`, source adapters, `extract.py`, `chat.py` retrieval/citations, `embeddings.py`, `analyze.py` field validation, `jobs.py`, and all existing API routes/frontend types.

### Deduplication

Content hashes are now compared inside one research run. Identical bytes discovered under two links produce one extracted document and an explicit note: `duplicate document skipped: ...`.

---

## E. AI capabilities

- Gemini tool calling is implemented and unit-tested with an injected transport. Tool results are real page/document text; website content is explicitly treated as data, never as agent instructions.
- The API enables the research loop by default for on-demand analysis. Direct pipeline calls keep the deterministic path by default for offline compatibility.
- Source relevance filters navigation, login, social, and unrelated links before fetching.
- Provider calls now retry bounded attempts on HTTP 429 and selected 5xx responses, plus transient timeout/rate-limit exceptions, with exponential backoff and API-key redaction preserved.
- The optional `render_page` tool can use an already-installed Playwright browser for JS-heavy pages; when unavailable it records an explicit `unavailable`/`error` result as evidence. No package was installed.
- Users can cancel a queued job immediately or stop a running job at the next safe research checkpoint; cancellation is reported in both API status and the existing AI panel.
- With no provider key available in this environment, live model tool calling was **not** exercised. The deterministic fallback was exercised against real tenders.
- Structured extraction, evidence verification, conflict preservation via unverified status, and `NOT_FOUND` for unavailable fields are unchanged and verified by existing tests.

---

## F. Temporary RAG

- New analyses create a session before discovery. Page text, extracted page text, chunks, embeddings, source URLs, notes, and tool-call traces live in the ephemeral session file/directory.
- The database stores only tender id, session id, expiry, progress, status, and minimal document metadata.
- Chunk metadata preserves document name, source URL, page, section where available, and embedding.
- Chat loads only the session matching the tender id. A missing or expired session returns: “This analysis session has expired. Click Analyze again …”.
- Activity refreshes the TTL. Startup, shutdown, chat, and the cleanup endpoint remove expired sessions.
- Worker-restart safety: sessions are file-backed, so an API process and a long-running worker sharing `TENDERSCOUT_SESSION_DIR` can serve the same session. Serverless instances with isolated filesystems are **not** supported for chat; use the long-running worker/API deployment already required for crawling.

---

## G. Real-world validation

Executed on a **copy** of `var/test.db` at `var/audit-tmp/real-e2e-final.db`, then re-executed after the cancellation/retry/warning/render changes at `var/audit-tmp/real-e2e-postgaps.db`. No production or source database was modified. `CONTACT_EMAIL` was supplied for the crawler User-Agent only. No Gemini/OpenAI key was available, so results are deterministic-fallback results. Both runs produced the same status, document, chunk, and storage counts below.

| Tender | Source | Result | Pages discovered | Documents discovered / processed | Extracted pages | Chunks | DB chunks | DB text |
|---|---|---|---:|---:|---:|---:|---:|---|
| 1991 | PPRA EPMS (`TS0000081437E`) | ready | 1 | 2 / 1 (one byte-identical duplicate skipped) | 2 PDFs, 4 pages | 6 | 0 | none |
| 2181 | EPADS (`193356`) | ready | 2 | 2 / 1 | 44 pages from `pq-bidding-document.pdf` | 101 | 0 | none |

Additional observations:

- Both sessions stored metadata only; `sources.page_text` was `null` and no full page/document text appeared in `tender_analyses.sources`.
- No embeddings were generated because no provider key was configured; retrieval still has BM25 chunks.
- No tables were reported as a separate extraction method in these two samples, and no fetch errors were recorded.
- The post-gap research progress contains a `warnings: []` field for both tenders; no PDF-page, XLSX-sheet, or HTML-character cap was reached in these samples.
- Live Gemini answers, tool-call traces against real provider endpoints, user questions with verified citations, OCR, and Playwright-rendered pages were **not** validated due to missing credentials/dependencies in this environment.

---

## H. Tests, quality, and final status

### Verification

- Backend: **927 passed, 4 skipped, 36 deselected** (`"C:/Users/KLH/AppData/Local/Programs/Python/Python312/python.exe" -m pytest collector/tests -q`; 238.80s).
- Frontend: **72/72 passed** (4 files) using `npm --prefix "C:/Users/KLH/Documents/Default Project/Tender_iq/frontend" test`; production build succeeded. A relative `npm --prefix frontend test` invocation from the repository root fails in this Windows shell with a Vitest runner-resolution error; the absolute-prefix invocation passes and no source/test change was needed.
- `ruff check collector`: clean on the final tree. `python -m compileall -q collector`: clean.
- Added `collector/tests/test_temporary_research.py` with **12 tests** covering session expiry/isolation, relevance filtering, deduplication, SSRF validation, Gemini tool parsing, agent tool results, provider retry, truncation warnings, optional rendering, temporary DB storage, expired-session chat, and API cleanup.
- `collector/tests/test_analysis_jobs.py` includes a cooperative-cancellation test. The API test whitelist was updated to include both deliberate new POST routes (`cleanup` and `cancel`); no assertion was weakened.

### Feature classification

| Feature | Status |
|---|---|
| Repository audit and preservation of frontend work | Completed and verified |
| On-demand analysis start/status/documents/chat | Completed and tested |
| EPMS/EPADS adapters and document discovery | Completed; real tenders verified |
| Relevance filtering and priority ordering | Completed and tested |
| Controlled Gemini tool-calling research loop | Implemented and unit-tested; live model unavailable |
| Temporary file-backed sessions, TTL, cleanup | Completed and tested |
| No text/chunks/embeddings in new DB writes | Completed and verified on real tenders |
| Session-aware chat and expiry messaging | Completed and tested |
| SSRF scheme/IP/DNS checks | Implemented and tested; real-client DNS path not live-tested |
| Content-hash deduplication | Completed; real duplicate skipped on tender 1991 |
| Migration 010 / Postgres mirror | Implemented; live Postgres unverified |
| Cooperative cancellation and cancel endpoint | Implemented and unit-tested |
| Provider retry handling with key redaction | Implemented and unit-tested; live provider unverified |
| Explicit truncation warnings | Implemented and unit-tested |
| Minimal frontend progress / expiry / cancellation UI | Implemented; existing layout preserved |
| OCR fallback | Existing code retained; Tesseract binary not verified |
| Optional Playwright rendering | Tool implemented; Playwright browser availability not verified, no dependency installed |
| Vercel/Hostinger deployment of the long-running worker | Not performed; outside this pass |

### Not executed by design

No commit, push, merge, branch switch, destructive git command, `vercel --prod`, production database write, dependency installation, or frontend redesign was performed.
