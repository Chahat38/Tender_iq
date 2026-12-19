# TenderScout AI

Collects public Pakistani (and international) tender notices, stores
them locally, finds duplicates across sources, classifies them with a
deterministic AI stage (optionally LLM-assisted), scores relevance per
user, raises alerts, and serves everything through a read-only JSON
API.

Three cooperating pieces:

| Piece | What it is |
| --- | --- |
| **Collector** (`collector/`) | Python 3.12 CLI: polite crawlers → SQLite (default) or Postgres → dedup → analysis → matching → alerts |
| **API** (`collector/api.py`) | Read-only FastAPI over the same database (JSON, FTS5 search, no writes) |
| **Frontend** (`frontend/`) | Vite + React + TypeScript app (see `frontend/README.md`) |

## Live demo

* Frontend: <https://tenderscout-app.vercel.app>
* API: <https://tenderscout-api.vercel.app> (`/health`, `/docs`)

The current deployment serves the bundled SQLite snapshot (2,344
notices from 12 sources, refreshed by the daily `collect` workflow), so
it is a read-only demo rather than a live database. For live
collection, run the collector against Supabase/Postgres and set
`DATABASE_URL` on the Vercel API project.

UNDP is shown on the Sources page as **researched but not collected**:
its procurement portal's `robots.txt` disallows automated access, so the
app does not scrape it. See `DECISIONS.md` for the blocker and the
official-feed/manual-export options.

## Quickstart

```bash
python -m pip install -r collector/requirements.txt

# Offline demo run (fixture HTML, no network, no secrets):
python collector/main.py --offline --adapter kppra_active_tenders
python collector/main.py --offline --adapter epads

# Tests (offline by default; network/Postgres tests are opt-in):
python -m pytest

# Read-only API:
python collector/api.py --port 8000
# → http://127.0.0.1:8000/docs
```

Live collection needs a contact address (crawler User-Agent; the
compliance gate refuses to run without it):

```bash
export CONTACT_EMAIL=you@example.org
python collector/main.py --adapter ppra_epms --enrich-details
```

### Local demo through XAMPP (Windows)

The app is FastAPI + React, so XAMPP's Apache only serves the built
frontend and reverse-proxies API calls; MySQL is not used (the demo reads
SQLite). Build for a subpath, seed the demo database, and start the API:

```powershell
cd frontend
$env:VITE_API_BASE="/ts-api"
npx vite build --base=/tenderscout/
cd ..
New-Item -ItemType Directory -Force var | Out-Null
Copy-Item collector\demo\db.tenderscout var\tenderscout.db
python collector\main.py --db var\tenderscout.db --backfill-taxonomy
python collector\api.py --db var\tenderscout.db --host 127.0.0.1 --port 8017
```

Enable `mod_proxy_http` in `C:\xampp\apache\conf\httpd.conf`, add the
following to `C:\xampp\apache\conf\extra\httpd-vhosts.conf`, then restart
Apache:

```apache
Alias /tenderscout "C:/path/to/Tender_iq/frontend/dist"
<Directory "C:/path/to/Tender_iq/frontend/dist">
    Require all granted
    Options -Indexes
</Directory>
ProxyPreserveHost On
ProxyPass /ts-api/ http://127.0.0.1:8017/
ProxyPassReverse /ts-api/ http://127.0.0.1:8017/
```

Open <http://localhost/tenderscout/>. Keep the trailing slashes on the
`ProxyPass` paths; without them Apache forwards `//health` and FastAPI
returns 404.

## Collector pipeline

Every collection run executes the full chain, each stage printing its
own report line:

```
fetch (compliance-gated) → store → dedup → AI analysis → alerts
```

| Stage | What it does | Standalone mode |
| --- | --- | --- |
| fetch/store | PoliteClient (robots.txt, 2.5 s delay, identifying UA), normalized upserts, change history | `--adapter KEY [--offline] [--enrich-details]` |
| dedup | Exact-reference + fuzzy cross-source duplicate merging with a human review queue | `--dedup-only` |
| documents | Content-addressed download (sha256), PDF/DOCX text extraction | `--documents [--docs-limit N] [--docs-dir DIR] [--docs-retry-failed]` |
| analysis | `opportunity_ai` rows: category, keywords, requirements, date conflicts (LLM optional) | `--analyze-only` |
| matching | `opportunity_matches`: deterministic 0–100 relevance per user | `--match-user ID [--match-limit N]` |
| alerts | `new_match`, `deadline_approaching`, `opportunity_updated`, `corrigendum` (at most once per user/opportunity/type) | `--alerts-only` |

Other modes: `--search QUERY`, `--rebuild-index`,
`--backfill-taxonomy` (fill city/province/sector/department on rows
collected before those fields existed; also runs after every scheduled
collection), `--reclassify-sector` (re-run the subject classifier over
every stored tender, write `sector` + `secondary_sector` +
`sector_source`, and keep user corrections).

## Sources

| Adapter key | Source | Status |
| --- | --- | --- |
| `ppra_epms` | Federal PPRA e-procurement (Tender/PQ/RFP/EOI) | live |
| `kppra_active_tenders` | KPPRA active tenders | live |
| `epads` | EPADS federal opportunities | live |
| `ajk_ppra` | AJ&K PPRA advertisements | live |
| `gb_ppra` | GB PPRA procurements | live |
| `pakrail` | Pakistan Railways tenders | live |
| `pia` | PIA tenders | disabled (robots.txt forbids) |
| `sindh_sppra` | SPPRA Sindh e-procurement | live |
| `punjab_eproc` | Punjab eProcurement (Punjab PPRA notices) | live |
| `ptcl` | PTCL tenders | disabled (robots.txt forbids) |
| `ndma` | NDMA tenders | live |
| `pof` | Pakistan Ordnance Factories (POF) tenders, via the public PPRA EPMS listing | live |
| `world_bank` | World Bank procurement notices (Pakistan) | live |

The Sources page also shows a **requested-source coverage** matrix. It
keeps blocked or login-only organizations visible without adding them to
the collectable source filter:

| Requested name | Coverage | Why |
| --- | --- | --- |
| Zong | Login Required | Vendor portal; no public tender listing found |
| Jazz | Login Required | Vendor portal; no public tender listing found |
| NDC | Not Tested | National Defence Complex; no verified public procurement domain |
| C4I | Not Tested | No verified public procurement domain |
| POF | Active | `pof.gov.pk` returns a Cloudflare 403 challenge and is not crawled; POF's own notices are collected from the public PPRA EPMS listing |
| UNDP Pakistan | Restricted | Both notice hosts return `Disallow: /`; manual CSV/HTML import only |
| PPPPRA | Active via Punjab eProcurement | Appears to mean Punjab PPRA; official notices collected there |

Never crawled because access is forbidden: ADB (bot wall), NHA (robots
403), KPT (robots fetch fails, tenders mirrored on EPADS), WAPDA RSS
(endpoint dead). UNDP's parser is kept offline-only in
`collector/adapters/undp.py` but deliberately not registered. POF's own
site is not fetched either (its challenge would have to be bypassed); the
`pof` adapter instead keeps POF's rows from the PPRA EPMS listing it
advertises on.

**Policy:** public pages only, no auth/CAPTCHA bypass, robots.txt is
authoritative, `CONTACT_EMAIL` in the User-Agent, sources whose terms
forbid automation are marked non-active and reported by
`python scripts/compliance_check.py` (exit 1 on any violation; the
collection workflow runs the same gate before crawling).

## Browse filters

The UI filters by city, province, sector and department. Provinces and
cities come from the closed vocabulary in `collector/taxonomy.py` (all
Pakistani districts and major cities), so the dropdowns are complete
even on a fresh database; sectors and departments are data-driven facets
(`/sectors`, `/departments`). The collector derives the fields from text
the source already states (title, organization, description, location)
and never overwrites an adapter-supplied value. City matching also
searches the organization, title and description, because several
portals leave `location` empty and name the city only in the title.

To fill the fields on rows stored before this feature:

```bash
python collector/main.py --backfill-taxonomy
```

## Filters and search

One filter engine (`collector/filters.py`) builds the WHERE clause for
`/opportunities`, `/opportunities/query`, `/search`, `/facets`, the
counts and the SQLite/Postgres backends. A count therefore always equals
the records the same filters return.

* **Keyword scope:** the FTS5 index covers the title, description,
  category, location and reference number. The buyer (organization) is
  not indexed, so searching "Punjab" never returns a tender only because
  the buyer is the Punjab Information Technology Board. An exact
  reference-number match ranks first; title hits outrank description
  hits.
* **Exclude words (`exclude=`):** up to 10 comma-separated terms. A
  tender is dropped when a term appears as a whole word in its title,
  description or category. The buyer name is never read. SQLite checks
  the FTS index, Postgres uses word-boundary regex; both return the same
  rows.
* **Status (`status=`):** `open` (no deadline or a future one), `closing`
  (next 7 days), `closed` (deadline passed). Closed tenders are hidden by
  default because the API's live view excludes past deadlines; set
  `status=closed` or a deadline window to see them.
* **Buyer (`buyer=`):** substring match on the canonical organisation
  name. The keyword box never searches it.
* **Industry:** `collector/taxonomy.py::classify_sector` decides the
  industry from title + items/scope + description (never the buyer).
  "Other" means no rule matched and never appears under a selected
  industry. The IT include/exclude table is data at the top of that
  section and is covered by 60 unit-test titles.
* **Notifications and alerts:** `/notifications` accepts the same
  industry, source, buyer, city and exclude filters. The alert worker
  reads `profiles.exclude_words` and skips a matching tender for every
  alert type, so a notification never shows a tender the user filtered
  out.
* **UI:** the filter bar has buyer, status and exclude-word chips; the
  active filters live in the URL query string (`#/tenders?industry=...`),
  so a view can be shared and the back button works. Default sort is
  soonest closing first. On a phone the filters collapse into one
  "Filters (n)" button, and the intro panel shrinks so the first tender
  is visible on the first screen.
* **Sources page:** a source whose latest run stored nothing shows
  "No data", not "Active". Adapter class names and raw error text are not
  shown to the public.

## Documents and OCR

| Endpoint | Purpose |
| --- | --- |
| `GET /health` | liveness + coarse row counts |
| `GET /sources` | registered sources with status, tender count, last crawl and last error |
| `GET /coverage` | all 12 requested organizations, including blocked/login-only entries |
| `GET /opportunities` | newest-first page (filters, capped limit) |
| `POST /opportunities/query` | same, JSON body with tri-state deadline filter |
| `GET /opportunities/{id}` | one opportunity + documents + update history |
| `GET /opportunities/{id}/analysis` | stored analysis summary of one opportunity |
| `POST /opportunities/{id}/analysis` | legacy wrapper around the staged fetch (background job, feature-flagged) |
| `GET /opportunities/{id}/analysis/run` | progress and stored result of that read |
| `POST /opportunities/{id}/fetch/start` | stage 1: read the stored `source_url`, save page details, list document candidates and nested viewers |
| `POST /opportunities/{id}/fetch/document` | stage 2: download, hash, extract and store one candidate file |
| `POST /opportunities/{id}/fetch/finish` | stage 3: index stored pages and save the analysis |
| `GET /opportunities/{id}` | includes `fetched_details` read from the source page |
| `GET /opportunities/{id}/documents` | document links with access, extraction, warnings, duplicate and content hash state |
| `GET /documents/{id}/file` | download the stored content-addressed copy |
| `POST /opportunities/{id}/chat` | answer a question from this tender's stored pages only |
| `GET /search?q=` | FTS5 full-text search (bm25) |
| `GET /locations` | city facet (`?include_all=true` = complete city list) |
| `GET /provinces` | province facet (`?include_all=true` = canonical 7 provinces) |
| `GET /sectors` | sector facet |
| `GET /departments` | department facet |
| `GET /alerts?user_id=` | user alerts (optional `unread_only`) |
| `GET /matches?user_id=` | per-user relevance matches (`min_score`) |

Hardening: per-IP rate limit (`TENDERSCOUT_RATE_LIMIT`, default
300/min, `0` disables; over-limit → 429 + `Retry-After`), security
headers (`nosniff`, `X-Frame-Options`, `Referrer-Policy`), capped page
sizes, no internal columns (`raw_content`, `storage_path`, dedup
columns) in any response. Errors: 404 unknown ids, 422 bad params,
503 without FTS5 (search only), 500 without SQL/path leaks.

## Storage

* **SQLite** (default) — collector + API on one box; FTS5 search.
* **Postgres/Supabase** — set `DATABASE_URL`; the migrations under
  `supabase/migrations/` define the contract (tables, indexes, RLS).
  Apply them in filename order: `001_init.sql` is the initial schema
  (already includes `sector`/`department`), and `002`/`003` are
  additive, idempotent updates for databases created earlier.
  `python scripts/migrate_sqlite_to_postgres.py` copies a SQLite file
  over and applies every migration; `python scripts/validate_sql.py`
  parses them with PostgreSQL's own grammar (pglast) before CI ever
  ships them.

The table/field names are a fixed contract with the frontend and
Supabase — never renamed, only added to. See `DECISIONS.md`.

## Environment

All variables are documented in `.env.example`. Required for live
crawling: `CONTACT_EMAIL`. Optional: `DATABASE_URL`,
`TENDERSCOUT_DB_PATH`, `TENDERSCOUT_DOCUMENTS_DIR`, `OPENAI_API_KEY`,
`OPENAI_BASE_URL`, `TENDERSCOUT_LLM_MODEL`, `SLACK_WEBHOOK_URL`,
`TENDERSCOUT_RATE_LIMIT`, `TENDERSCOUT_CORS_ORIGINS` (comma-separated
browser origins, default `*`), `TEST_DATABASE_URL` (Postgres tests only),
`TENDERSCOUT_STALE_NO_DEADLINE_DAYS` (default 30; undated rows older than
this are pruned), `TENDERSCOUT_ADAPTIVE_K` (default 3 consecutive listing
pages without an open tender before pagination stops) and
`TENDERSCOUT_MAX_PAGES_<SOURCE>` (per-source safety cap, e.g.
`TENDERSCOUT_MAX_PAGES_GB_PPRA`).

### Continuous crawling and production persistence

`.github/workflows/collect.yml` runs every 6 hours (`cron "0 */6 * * *"`).
It restores the previous SQLite snapshot before crawling, upserts every
row by `(source_id, external_id)` (new rows are created, changed rows are
updated with change history, unchanged rows only refresh `last_seen_at`),
prunes expired rows and stale undated rows, rebuilds the index and
commits the refreshed snapshot. A manual **workflow_dispatch** run accepts
a `sources` input (space/comma-separated adapter keys) to re-run only
those sources.

For production set `DATABASE_URL` as a repository secret for the
collector workflow **and** as an environment variable on the Vercel API
project. With `DATABASE_URL` set the collector writes to Postgres, no
snapshot is restored or committed, and the API reads the same database.
Apply the migrations under `supabase/migrations/` in filename order
(including `012_crawl_quality.sql`, which adds `sector_confidence` and
document `kind`).

`python collector/main.py --coverage-report` prints per source: last-run
listed/found vs stored/open/expired/new/updated and any error. After a
crawl, run `python collector/main.py --reclassify-sector` to re-run the
subject-only classifier over stored rows. Keyword search is strict AND
across every word (word stems) in title, organization, description and
extracted document text; the only synonyms are the documented
`SYNONYMS` map in `collector/search.py`.

The on-demand document read is off by default. Set
`TENDERSCOUT_ANALYSIS_ENABLED=1` and a shared
`TENDERSCOUT_ANALYSIS_TOKEN`; the browser sends the same value as
`VITE_ANALYSIS_TOKEN`. `GEMINI_API_KEY` (or an OpenAI-compatible key)
enables the model pass; without a key the label-value fallback runs.
`TENDERSCOUT_ANALYSIS_ALLOW_UNAUTHENTICATED=1` is for a local test only.
The old `/ai/analyze`, `/ai/dedup` and `/ai/rfp` routes were removed.

Fetch runs are staged for serverless hosts: the UI sends only the
opportunity id, the backend always uses the stored `source_url`, saves
page label/value details in `opportunity_detail_fields` and downloaded
document metadata/warnings in `opportunity_documents`, and keeps run
state in `opportunity_fetch_runs` (migration 011). A finished fetch is
cached for `TENDERSCOUT_FETCH_CACHE_SECONDS` (default 600); Refresh
sends `force=true`. Limits: `TENDERSCOUT_FETCH_RUNS_PER_MINUTE` (default
5 starts per IP per minute) and `TENDERSCOUT_FETCH_CONCURRENT` (default
2 active runs). `python collector/scripts/doc_coverage.py [--json]`
reports document-link coverage and captcha/login gating per source.

The same feature flag enables the on-demand RAG path for every source,
including EPADS. Each document is chunked and stored per tender in
`tender_document_chunks` (migration 007). Unchanged documents keep
their existing chunks and embeddings; only new or changed documents
are extracted and embedded. Chat retrieval is limited to the selected
`opportunity_id`. `TENDERSCOUT_EMBEDDING_MODEL` overrides the embedding
model (default `gemini-embedding-001`); without a key, chunks are still
stored and retrieval uses BM25 only. Apply migrations 007 and 011 to
Postgres before enabling the feature there; production migrations are
not automatic.

## Testing & CI

```bash
python -m pytest                 # offline suite (default; what CI runs)
python -m pytest -o addopts="-ra" -m network   # live source smoke tests
python -m pytest -m postgres     # RLS tests (needs TEST_DATABASE_URL)
```

The `network` suite drives the real pipeline (compliance gate →
polite listing pass → bookkeeping) once per registered source, so
`-o addopts` is needed to override the default exclusion in
`pytest.ini`.

* `.github/workflows/ci.yml` — lint (ruff), byte-compile, validate
  migration SQL, offline suite; a second job runs the `postgres`
  RLS/storage tests against a disposable Postgres 16 service
  container (no `TEST_DATABASE_URL` needed in CI).
* `.github/workflows/collect.yml` — every 6 hours, single runner:
  restore snapshot → compliance gate → collect every source (upsert) →
  reclassify sectors → prune expired/stale rows → document fetch →
  commit snapshot (skipped when `DATABASE_URL` is set); alerts via
  `SLACK_WEBHOOK_URL`. Manual dispatch can pass `sources`.

## Deploy to Vercel

The demo runs as two Vercel projects: a static React frontend and the
FastAPI/collector as a Python serverless function (`api/index.py`,
`vercel.json`, `requirements.txt` at the repo root). With `DATABASE_URL`
set the API serves straight from Supabase/Postgres — `GET /search` is
then served by the ILIKE/GIN fallback in `PostgresStorage` instead of
SQLite FTS5 (`api.py` `/search` branch).

1. **Supabase** — create a project, open the SQL editor, and run the
   files in `supabase/migrations/` in filename order (`001_init.sql` is
   the full initial schema; `002`/`003` add fields to databases created
   before them and are safe to re-run). Grab the project's connection
   string from Settings → Database (session pooler works fine for a
   read-mostly demo).
2. **API project** — at the repo root: `vercel login`, then
   `vercel` (create project `tenderscout-api`, framework "Other"). Set the
   environment variable `DATABASE_URL=<connection string>` and re-deploy.
   The function is `api/index.py` (ASGI `app`); the current production
   alias is <https://tenderscout-api.vercel.app>, with routes such as
   `/opportunities`, `/opportunities/{id}`, `/search`, … The project is
   GitHub-connected, so every push to `main` (including the daily
   `collect: refresh demo snapshot` commit) builds and promotes a new
   production deployment — do not run `vercel deploy` locally for data
   refresh.
3. **Frontend project** — build with the API base set, then deploy from
   `frontend/`:
   ```bash
   cd frontend && npm install
   # cross-env or PowerShell: $env:VITE_API_BASE="https://tenderscout-api-chahat38s-projects.vercel.app"
   VITE_API_BASE=https://tenderscout-api-chahat38s-projects.vercel.app npm run build
   vercel --prod          # project tenderscout (framework: Vite)
   ```
   `frontend/vercel.json` proxies `/api/*` to the API project's *canonical*
   production domain, not to the `tenderscout-api.vercel.app` alias:
   `vercel alias` domains are static snapshots and keep serving the
   deployment they were created for, so pointing the proxy at an alias
   freezes the data. The frontend project's Root Directory must be
   `frontend` before Git auto-deploy is enabled for it; with the default
   `.` the repo root (the API) is built instead.
   The app calls `${VITE_API_BASE}` for every endpoint; without it the
   built app assumes a same-origin `/api` proxy. The API allows the
   static frontend origin through CORS by default (`*`); set
   `TENDERSCOUT_CORS_ORIGINS` to a comma-separated allow-list to narrow
   it.

Optional hardening: a Supabase/RLS read-only role keyed to the frontend
doesn't fit the API-first design here, so keep `DATABASE_URL` server-side
secret and serve the UI as a plain static site.

## Documents and OCR

The `--documents` mode downloads queued PDFs/DOCX files through the same
polite client (robots.txt, 2.5 s delay, identifying User-Agent) and
stores them content-addressed. `collector/documents.py` reads every PDF
page by page: the embedded text layer first; only a page with less than
40 characters is rasterised at 300 dpi and OCR'd with Tesseract
(`eng+urd`). Each page keeps its number, text, method (`text`/`ocr`) and
OCR confidence.

Install the OCR stack before using `--documents --docs-ocr`:

```bash
# Debian/Ubuntu
apt-get install tesseract-ocr tesseract-ocr-urd poppler-utils
python -m pip install pdf2image pytesseract
```

A password-protected or corrupt PDF is marked `extraction_status =
failed: <reason>` and the run continues. A page whose OCR fails keeps its
empty text layer; the document is never dropped. The report line prints
downloaded, extracted, OCR-read, extract-failed and fetch-failed counts.

Crawl detail pages for every source that has a detail parser:

```bash
python scripts/crawl_details.py --enrich-limit 300
python scripts/crawl_details.py --adapter ppra_epms --download
```

The script names each listing-only source and skips it, so a source
without a detail parser is visible, not silently counted as success.
Only POF, PPRA EPMS and PTCL have detail parsers today.

Stored files are served by `GET /documents/{id}/file`, and the detail
page shows a "Download PDF" button only when the file is on disk. If the
database kept a path but the file is gone, re-queue those rows:

```bash
python collector/main.py --db var/tenderscout.db --docs-recheck-missing
```

Check why a tender has no PDF:

```bash
python scripts/report_documents.py --db var/tenderscout.db
```

The table shows, per source, how many tenders exist, how many carry a
document link, how many files are stored, and how many links are still
pending or failed. A tender with no link means the portal published no
document. `--docs-source "GB PPRA"` limits a `--documents` run to one
source.

`--documents` has no per-run cap by default (`--docs-limit 0` = every
queued document). Newest tenders come first and a fetched row leaves the
queue, so each run resumes where the last stopped. `--retry-failed`
re-queues failed fetches.

`--extract` reads the stored page text with deterministic rules and
writes `opportunity_field_provenance`: reference number (full, never
digits only), closing date and time, bid security, document fee, funding
source, submission method and eligibility. Every value keeps its page,
source sentence, method (`rule`) and confidence. A field the text does
not state is absent, never guessed. `GET /opportunities/{id}` returns
these fields as `extracted_fields`.

Saved browse filters feed the alerts. `PUT
/profiles/{user_id}/preferences` with `sectors`, `source_ids` and
`buyers` stores them; `GET` returns them. An empty list means "no
preference". The alert worker skips a tender that fails a saved filter,
for all four alert types. The filter bar has a "Save for alerts" button
that saves the current industry, sources and buyer. Migration `005_saved_filters.sql` adds the
columns on Postgres.

Each source line in the `--documents` run also prints its own
"documents found / downloaded / failed" counts.

A user can report a wrong industry. `POST
/opportunities/{id}/sector-correction` with `{"user_id": ..., "sector":
...}` stores the old value in `sector_corrections`, sets the new sector
and marks `sector_source = "user"`. `--reclassify-sector` never
overwrites a user correction. The detail page has the matching "Wrong
industry?" control. There is no sign-in yet, so the page sends an
anonymous device id.

Buyer names are cleaned for display only: a trailing bracket that
repeats the name ("HEC (HEC)") is dropped, extra spaces are collapsed,
and a useful acronym such as "(PIMS)" is kept. The stored value never
changes.

Export user industry corrections as labelled data:

```bash
python scripts/export_sector_corrections.py --out corrections.csv
```

The CSV has one row per correction and never copies tender text.

Measure the industry classifier against labelled data:

```bash
python scripts/eval_sector.py labelled_sample_200.csv
python scripts/eval_sector.py --demo   # 60-title developer table
```

## Layout

```
collector/            Python package (CLI entry: main.py / api.py)
  adapters/           source adapters (PPRA, KPPRA, EPADS, AJK/GB PPRA, Railways, PIA,
                      Sindh/Punjab, PTCL, NDMA, World Bank)
  fixtures/           saved HTML for offline runs
  tests/              pytest suite (offline default)
  documents.py        document download/hash/extraction
  dedup.py            cross-source duplicate detection
  ai.py               analysis + relevance matching
  alerts.py           user-facing alert worker
  compliance.py       crawl gate, ops.py operational alerting
scripts/              migration, SQL validation, fixtures, compliance check
supabase/migrations/  Postgres contract + RLS
frontend/             React app (see its README)
DECISIONS.md          architecture decisions and their trade-offs
```
