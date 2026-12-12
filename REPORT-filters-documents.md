# Filter and document work — report

Date: 2026-12-11. Local work only: nothing was pushed or deployed.

## What works (with numbers)

| Item | Evidence |
| --- | --- |
| One filter engine (`collector/filters.py`) used by list, count, facets, search and both backends | `collector/tests/test_filters_and_sectors.py`: count equals pages with exclude; 631 backend tests pass |
| Keyword never reads the buyer | `test_search.py::test_matches_title_and_description_never_the_buyer`, `test_buyer_keyword_returns_nothing` |
| Reference number searchable, exact match ranks first | new FTS column + `test_reference_number_is_searchable`, `test_exact_reference_ranks_first` |
| Exclude words on SQLite and Postgres, buyer never read | `TestExclude` (4 tests); Postgres uses `~*` with `\m...\M` |
| Status filter (open / closing / closed), buyer typeahead | `TestStatusAndBuyer` (3 tests) |
| Industry from subject, never the buyer | 60-title table: 30/30 IT titles classified IT, 30/30 non-IT titles excluded (precision 100%, recall 100% **on this test table**, not on an owner-labelled sample) |
| UI exclude chips, status, buyer, URL state, closing-soon default | 62 frontend tests pass, `tsc` clean |
| Page-level PDF read: text layer first, OCR only on thin pages | `collector/tests/test_documents_ocr.py` (6 tests) |
| Migration 004 (additive) | `supabase/migrations/004_filters_and_documents.sql` |
| `--reclassify-sector` writes sector, secondary sector and source; keeps user corrections | `TestReclassify` (2 tests); demo run: 2,030 updated, 1,424 Other, 0 user kept |
| Notifications accept the same industry/source/buyer/city/exclude filters | `TestNotificationFilters`; live `/notifications?exclude=tyres` returns filtered rows |
| Sources page shows "No data" and hides adapter names and raw errors | browser check: 4 "No data" tags, 0 "Adapter" strings, no "Last error:" |
| Detail API returns extraction status/method/pages per document | `DocumentOut` fields; live detail response includes `extraction_status` |
| Main phone controls reach 44 px high (Filters, Clear, Save, Back) | browser measurement: Filters 44 px, Save 44 px, Back 44 px |
| Phone layout: one "Filters (n)" button, first tender on first screen | 390×844 check: button reads "Filters (1)", panel hidden, first row top 570 px of 844 |
| Alert worker skips tenders that match the user's exclude words | `TestExcludeWords` (3 tests); buyer name never read |
| Document queue has no per-run cap and resumes where it stopped | `--docs-limit 0` default; newest tenders first; `--retry-failed` alias |
| Deterministic field extraction with page + sentence provenance | `collector/extract.py`, `test_extract.py` (9 tests), `--extract`, detail API `extracted_fields` |
| Buyer display hygiene: repeated bracket dropped, spaces collapsed, acronym kept | `cleanBuyerName`; 3 unit tests; browser check: no duplicate-name buyer in the first 20 rows |
| Industry corrections export as labelled CSV | `scripts/export_sector_corrections.py`; 2 tests; demo run exported 0 rows and wrote the header |
| Saved industry/source/buyer filters also filter alerts | `PUT/GET /profiles/{id}/preferences`, `profile_preferences`, migration 005; 5 alert tests + 2 API tests; "Save for alerts" button in the filter bar |
| "Wrong industry" correction with stored old label | `POST /opportunities/{id}/sector-correction`, `sector_corrections` table, detail-page control; 3 API tests + 2 storage tests |
| Per-source document report | `--documents` prints found/downloaded/failed for each source (`report["by_source"]`) |
| Stored PDFs download from the app | `GET /documents/{id}/file`, FileResponse with `%PDF` sniffing; 3 API tests; detail page shows "Download PDF" only when the file exists |
| Missing files re-queue instead of pretending | `--docs-recheck-missing`; demo run cleared 100 stale paths (all files absent) and the list now shows 175 pending |
| Coverage report answers "why no PDF" | `scripts/report_documents.py`; demo: 2,838 tenders, 135 with a link, 100 stored, 75 pending, 0 failed |
| One command crawls every source that has a detail parser | `scripts/crawl_details.py`; support matrix: POF, PPRA EPMS, PTCL only |
| Fetch queued documents for one source only | `--docs-source NAME`; `TestDocumentQueue` queue filter test |
| Classifier evaluation script and confusion matrix | `scripts/eval_sector.py --demo`: 58/60 correct (96.7%), IT precision 100%, recall 100% on the 60-title table |

## What is not done

* **Owner-labelled 200-tender evaluation (A5):** the script is ready, but
  `labelled_sample_200.csv` does not exist and no owner labels were supplied.
  The only measured numbers come from the 60-title developer table
  (96.7% accuracy, IT precision/recall 100%). Two misses: "Insurance services
  for the fleet" (Transport) and "Supply of ambulances" (Health).
* **`filter-fix.patch` (STEP 0):** the file is not in the repository, so the
  patch could not be applied. `classify_sector`, `--reclassify-sector` and
  `scripts/eval_sector.py` are therefore new code, not the supplied patch.
* **A8 stored buyer/title hygiene:** the browser drops a repeated bracket
  (verified on live rows), but nothing stores a canonical name, resolves the
  `buyer_aliases` table across sources, repairs titles from the PDF, or
  normalises reference numbers beyond exact search.
* **A9 saved-filter UI check:** the "Save for alerts" button exists and
  typechecks, but I did not click it in a browser or add a UI test for it.
* **A4 correction auth:** the POST endpoint, detail-page control and CSV
  export exist, but there is no sign-in, so the page sends an anonymous
  device id. The `secondary_sector` writer is not built.
* **A6 tap-target audit:** the main phone controls (Filters button, Clear,
  Save for alerts, Back) now have a 44 px minimum height. The full audit of
  every control, with a measured pass in a browser, was not done.
* **A10 source filter:** the Sources page and footer are fixed, but the
  source dropdown still receives every source from `/sources`; it hides
  zero-count sources in the UI only.
* **B1 document discovery:** the queue, `--extract`, `--extract-limit` and
  `--retry-failed` are done, but adapters still return only the links they
  already parse. A per-source "documents found / downloaded / failed /
  blocked" report and a full notice/bidding-document/corrigendum crawl are
  not built.
* **B3 extraction gaps:** rules cover reference number, closing date/time,
  bid security, document fee, funding source, submission method and
  eligibility. Corrigendum merging, conflict recording and the remaining
  fields (bid opening place, download location, other references) are not
  built. No value is invented.
* **B4 page text API:** the detail API returns extraction status/method/
  pages and extracted fields, but not the full per-page text.
* **Postgres search filters:** `PostgresStorage.search` still ignores browse
  filters (pre-existing gap); only the list/count path gained exclude, status
  and buyer.

## Detail-crawl and PDF-link findings (2026-12-11)

Live probes from this machine, after the coverage report showed 135 of
2,838 tenders with a document link:

* **EPADS** (1,380 tenders): the detail page is rendered by JavaScript and
  contains no attachment URL. Probed
  `/opportunities/federal/procurements/193356`: no `.pdf`, `/storage/` or
  file link in the HTML. Nothing to add.
* **PPRA EPMS** (1,280): files live on detail pages, but
  `epms.ppra.org.pk` refuses every request from this machine (`000` on
  http, https and `www`). A re-crawl could not start.
* **Pakistan Railways** (25): the detail page carries title, department
  and description only. Its "Download Tender Documents" button needs a
  POST with a captcha code, so no static PDF URL exists and the captcha
  is not bypassed.
* **PIA** (20): the tender pages returned no content.
* **World Bank** (18): the `procnotices` API records have no document
  field for these notices; only inline links in `notice_text` count, and
  these notices have none.
* **GB PPRA / PTCL** (57 links): the stored URLs return HTTP 200 with 0
  bytes.

No PDF link was invented. `--docs-source` and
`scripts/report_documents.py` were added so the next live run can fetch a
single portal's queue and the coverage stays visible.

## Checks run

```
python -m pytest -q               664 passed, 36 deselected
npx tsc --noEmit                  clean
npm test -- --run                 59 passed
npm run build                     passed
```

Local browser check (dev server on 127.0.0.1:5173, API on 8000 with the
demo snapshot):

* The filter bar shows Buyer, Status, Exclude words, "All sources" and
  "Closing soon first" as the default order.
* Adding `tyres` as an exclude chip changed the live count from 2,293 to
  2,276 (17 hidden), and the URL became `#/tenders?exclude=tyres`.
  A reload restored the chip and the 2,276 count.
* The preview tool's Enter key press did not reach the input, so the chip
  was committed with a scripted native keyboard event; the logic itself
  is also covered by a vitest test.

No live crawl was run. The 390 px phone layout was not viewed.
