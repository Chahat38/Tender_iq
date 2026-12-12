# EPADS detail enrichment — plan (no code yet)

Status: **plan only**. No production code, no network collection, no schema
change. This document is waiting for the JSON endpoint and one response
sample from the browser Network tab (Fetch/XHR, without cookies or tokens).

## 1. Facts verified on 2026-12-12

| Check | Result |
|---|---|
| `https://epads.gov.pk/robots.txt` | **404** — no rules declared |
| `https://vendors.epads.gov.pk/robots.txt` | **404** — no rules declared |
| `https://pa.epads.gov.pk/robots.txt` | **404** — no rules declared |
| Listing page | server-rendered table; detail link `/opportunities/federal/procurements/{id}` |
| Detail page (`/opportunities/federal/procurements/235179`) | static HTML has the truncated title, `Download PDF` text with **no href**, and one link to `pa.epads.gov.pk/.../sbd` |
| Description, real dates, reference number, documents | arrive only through JS/AJAX — not in the static HTML |

`collector/registry.py:80-88` already records "robots.txt absent (404 -> no
restrictions declared)". The three new checks match that note.

A missing robots file means "no declared rules", not "allowed". The
PoliteClient rules still apply: 2.5 s delay, retries, honest User-Agent,
and a refusal whenever robots.txt *does* answer with a `Disallow`.

## 2. What is needed before any code

1. The exact JSON URL the detail page calls (Network tab, Fetch/XHR).
2. One full response body, saved as a file. Redact nothing that is printed on
   the page; remove only cookies, bearer tokens and CSRF values.
3. The request that produced it: method, query parameters, and any non-secret
   headers. State if it carries a CSRF token or a session cookie.
4. One second sample for a tender **without** a description, if easy to find.
   That fixes the "empty" case without guessing.

If the endpoint needs a login, a session cookie or a token that expires, the
answer is **no**: EPADS detail stays disabled and the UI fallback link
(“Open on source to view documents”) is the supported path. We do not store
credentials for this source.

## 3. Skeleton in `collector/adapters/epads.py`

```python
SOURCE_NAME = "EPADS"
BASE_URL = "https://epads.gov.pk"
# filled from the verified sample, not guessed
DETAIL_JSON_PATH = "/api/.../{id}"

class EpadsAdapter(SourceAdapter):
    def fetch_opportunity(self, ref: str) -> RawListing:
        """One detail record for ref, as source text (no parsing here)."""
        # offline: read fixtures/epads_detail_<ref>.json
        # online: self.get_html(url) is for HTML; use the PoliteClient for JSON
        #         response = self.http.get(url, params=..., headers=...)
        #         response.raise_for_status()
        #         body = response.json()  -> keep raw JSON text in raw_data
        #         return RawListing(external_id=ref, url=detail_page_url, raw_data={"json": body})

    def normalize_detail(self, raw: RawListing) -> NormalizedOpportunity:
        """Map verified JSON keys to the common schema; missing -> None."""
        # description, published_at, deadline, organization, reference_number,
        # location, procurement_type, document_urls
```

Points that the skeleton must respect:

* **Reuse `PoliteClient`.** It uses `requests`, checks robots.txt per origin,
  applies the delay and the retries. No new dependency, no `httpx` client.
* **Robots per host.** The listing is on `epads.gov.pk`. A document may be on
  `vendors.epads.gov.pk` or `pa.epads.gov.pk`. The client checks the host of
  each URL, so a block on one host stops that host only and is reported.
* **No Playwright.** The JSON is the only allowed route to the JS data.
* **Parse nothing twice.** `normalize_detail` is the only EPADS parser.
  `scripts/crawl_details.py` and the Crawlee path already call it through
  `adapter.run()`, so no second implementation appears.
* **Fill gaps only.** `merge_listing_with_detail` keeps the listing title,
  organization, dates and `external_id`; the detail page may add description
  and documents. A non-empty listing value is never replaced.
* **Dates.** If the JSON timestamp carries an offset, keep it. If it is
  naive, treat it as `Asia/Karachi` (the adapter already requires that zone).
  An unparseable date stays `None`. Never build `dd/mm` dates by hand.
* **Documents.** Keep only `http(s)` URLs, absolute, in page order,
  deduplicated. A `Download PDF` button with no href adds nothing.
* **Failures are per tender.** `RunResult.detail_failures` counts HTTP errors,
  JSON decode errors and schema drift. `RobotsDisallowedError` is a counted
  failure and is never bypassed. One bad tender never stops the run.
* **Offline is first-class.** `fetch_opportunity` reads
  `fixtures/epads_detail_<ref>.json` in offline mode, so every test runs with
  no network.

## 4. Behaviour change to note

Adding `fetch_opportunity` makes `supports_detail_enrichment()` return True for
EPADS (it only checks that override). From then on:

* `--enrich-details` starts visiting EPADS detail pages;
* the workflow passes `--enrich-limit 25`, so **25 EPADS tenders per run**
  get a detail page — the same first 25 each day, because the cap is a
  listing-order prefix with no "already enriched" check;
* `scripts/crawl_details.py` stops printing `EPADS: listing only, detail
  skipped` and starts crawling it.

So the small limit problem found in Phase 0 also applies here. A full fix
(a cursor or "skip when documents already stored") belongs to the Phase 2
work, not to this adapter.

## 5. Test plan (offline, temporary DB)

| Test | Expectation |
|---|---|
| populated fixture | description, dates, reference, documents filled |
| empty-description fixture | `description is None`, other fields intact |
| missing document list | `document_urls == []`, no exception |
| malformed JSON | `normalize_detail`/`fetch_opportunity` raises; run counts one `detail_failure` |
| robots refusal (fake client) | error counted, no retry bypass, listing row still stored |
| merge | listing snippet and listing dates are kept; detail adds only gaps |
| offline unknown ref | `FileNotFoundError`, same contract as PPRA |
| adapter.run offline | counts, `enriched`, `detail_failures` correct |

## 6. Out of scope

* Playwright or any headless browser.
* Logging in, storing cookies, or reading the vendor portal.
* Schema changes (documents already have a table).
* A UI change: the Phase 4 link is enough until documents are real.
* Punjab, Sindh, KPPRA, GB, PIA, Railways: separate per-source work; only real
  pages can say whether the generic extractor in Phase 2 fits them.
