# Crawlee Phase 2 Proposal — approval required

Date: 2026-12-11
Companion to: `CRAWLER_AUDIT.md`
Status: **Phase 2 spike implemented (opt-in).** See the implementation
report at the end of this document.

> **Update (2026-12-12):** the thread-based handler sketched below was
> replaced during hardening by **one child process per source**
> (`crawl.worker.worker_entry`), with deadline-bounded pipe reads and
> scoped process-tree cleanup. `CRAWLER_LIVE_VALIDATION.md` sections
> 5a-5b describe the current implementation. The sketch is kept as the
> original design record.

## Decision log

- Add libraries **one at a time**, with explicit approval before each.
- First library: **Crawlee**.
- Licence policy: **permissive only**. PyMuPDF (AGPL-3.0) is therefore
  excluded unless this decision changes later.
- Existing adapters, models, database contract, API, frontend, and
  uncommitted work must not be rewritten.

---

## 1. What Crawlee version is being evaluated

| Fact | Value |
| --- | --- |
| Package | `crawlee` |
| Latest version checked | `1.11.5` |
| Licence | **Apache-2.0** (permissive) |
| Python requirement | `>=3.10` (project uses 3.12.10) |
| Core crawl class | `BasicCrawler` |
| Queue | persistent request queue, file-system storage by default |
| Retries | per-request retry counter |
| Concurrency | `ConcurrencySettings` |
| State | `use_state()` and persistent request queue |

Relevant official API facts (Crawlee 1.11 docs):

- `BasicCrawler` takes `request_handler`, `max_request_retries`,
  `max_requests_per_crawl`, `concurrency_settings`,
  `request_handler_timeout`, `respect_robots_txt_file`,
  `retry_on_blocked`, and `use_session_pool`.
- `retry_on_blocked` defaults to **True** and tries to bypass bot
  protections. This project must set it to **False**.
- `respect_robots_txt_file` defaults to **False**. If Crawlee performs no
  network I/O (the proposed design), this stays False because
  `PoliteClient` remains the authoritative robots gate.
- `Configuration.storage_dir` controls where Crawlee keeps its queue and
  state.
- `Request.from_url(..., unique_key=..., label=...)` supports
  deduplication and routing without using Crawlee as an HTTP client.

---

## 2. Dependency impact — the blocker

Current pinned versions:

```
pydantic==2.9.2
fastapi==0.115.10
httpx==0.28.1          # declared but unused
requests==2.32.3
```

Crawlee 1.11.5 requires:

```
pydantic>=2.11.0
pydantic-settings>=2.12.0
impit>=0.13.2
protego>=0.5.0
psutil>=6.0.0
yarl>=1.18.0
cachetools>=5.5.0
more-itertools>=10.2.0
proclimits>=0.2.0
async-timeout>=5.0.1
colorama>=0.4.0
typing-extensions>=4.10.0
```

**Conflict:** `crawlee==1.11.5` cannot be installed alongside
`pydantic==2.9.2`. Something has to change.

Crawlee 0.6.5 is the last line checked that accepts Pydantic 2.9:

```
pydantic>=2.8.0,!=2.10.0,!=2.10.1,!=2.10.2
pydantic-settings>=2.2.0,<2.7.0
httpx>=0.27.0
```

But 0.6.5 is an older major line, pulls `browserforge` and
`apify-fingerprint-datapoints` into the core install, and is past the
current major's support window. It is a proof-of-concept option, not a
good long-term pin.

### Options

| Option | What changes | Risk | Recommendation |
| --- | --- | --- | --- |
| **A. Crawlee 1.11.5 + Pydantic upgrade** | `pydantic>=2.11,<3` in `collector/requirements.txt`; add `crawlee==1.11.5` | Medium: dependency upgrade, but the full 664-test suite can prove compatibility | **Recommended** if the upgrade is acceptable |
| **B. Crawlee 0.6.5, keep Pydantic 2.9.2** | add `crawlee==0.6.5` only | Low dependency churn, high maintenance risk (older/EOL, more core deps, different API) | Only for a throwaway spike |
| **C. Isolate Crawlee** | separate optional requirements/venv and a separate CI job | Low impact on the default environment, high operational complexity (two environments) | Fallback if A is not approved |
| **D. Defer Crawlee** | no change | None | Keep the audit only |

**Important:** upgrading Pydantic affects the collector environment. The
root `requirements.txt` used by the Vercel API currently also pins
`pydantic==2.9.2`. For a first spike I would keep the root file unchanged
and let CI prove the collector code under Pydantic 2.11. If the upgrade
is later adopted for production, both files should move together in a
separate, tested change.

---

## 3. Proposed first spike (source-level scheduler)

This is deliberately the smallest useful integration. It proves Crawlee's
queue, persistence, retries, statistics, and state handling **without
touching any adapter, model, API, database schema, or frontend file**.

### What Crawlee does

Crawlee is only a **task scheduler** here. It never fetches a tender URL
and never chooses a User-Agent. Every network request still goes through
the existing `PoliteClient` inside the existing adapter.

### New files only

```
collector/crawl/__init__.py          # optional package marker
collector/crawl/runner.py            # Crawlee runner + request/handler logic
scripts/crawl_with_crawlee.py        # opt-in CLI
collector/tests/test_crawl_runner.py # offline tests
```

### Existing files changed

```
collector/requirements.txt   # add crawlee; relax/upgrade pydantic per option A
.gitignore                   # ignore var/crawlee/ (Crawlee queue/state)
```

No other existing file is modified.

### Runner design

- One Crawlee `Request` per adapter:
  - `Request.from_url(adapter.base_url, unique_key=f"source:{key}", label=f"source:{key}")`
  - the handler reads the adapter key from the label (no unverified
    `user_data` assumptions).
- `BasicCrawler` configuration:
  - `concurrency_settings=ConcurrencySettings(max_concurrency=1, min_concurrency=1, desired_concurrency=1)`
  - `max_request_retries=0` (the adapter and `PoliteClient` already own
    retry/error policy; avoids duplicated side effects)
  - `retry_on_blocked=False`
  - `use_session_pool=False`
  - `respect_robots_txt_file=False` (Crawlee does no HTTP; `PoliteClient`
    enforces robots)
  - `request_handler_timeout=timedelta(minutes=150)` (CI job is 180 min)
  - `max_requests_per_crawl=len(selected_adapters)`
  - `configuration=Configuration(storage_dir="var/crawlee")`
- Handler (original sketch; now one child process per source):
  - `await asyncio.to_thread(_run_one_source, ...)`
  - `_run_one_source` opens its **own** `Storage` connection inside the
    worker thread, calls `ops.run_source(...)`, closes it, and returns a
    summary dict.
  - This is required because `Storage` defaults to
    `check_same_thread=True`.
  - The current code spawns `crawl.worker.worker_entry` in a child
    process instead, so a wedged source can be terminated and reaped.
- CLI:
  - `python scripts/crawl_with_crawlee.py`
  - `--adapter KEY` repeatable; default all registered adapters
  - `--offline` (fixtures; no network)
  - `--db PATH`
  - `--storage-dir PATH` (default `var/crawlee`)
  - `--enrich-details`, `--enrich-limit`
  - `--purge-queue` / `--resume-queue`
  - `--dry-run` (build requests and print them)

### Safety controls

- The compliance gate in `ops.run_source` is unchanged and still runs
  before any adapter network call.
- No `retry_on_blocked`, no session rotation, no proxy rotation, no
  browser fingerprinting.
- No CAPTCHA/auth/paywall handling.
- `max_concurrency=1` preserves the politeness budget.
- Crawlee storage lives under `var/crawlee/`, outside the database and
  outside any web root.

### Tests

1. Existing suite: `python -m pytest` must stay at 664 passed / 36
   deselected.
2. New unit tests:
   - request construction (unique keys, labels, adapter selection)
   - handler dispatch (monkeypatched `run_source`; no network)
   - per-thread storage opening/closing
3. New offline integration test:
   - run one fixture-backed adapter through the Crawlee runner into a
     temporary SQLite DB
   - assert the same row count and key fields as the existing CLI path
4. `ruff check collector scripts` and `python -m compileall -q collector scripts`.

### Rollback

Delete the three new files, remove `crawlee` from
`collector/requirements.txt`, and remove the `.gitignore` line. No
existing behaviour, schema, or API is affected.

---

## 4. What this spike deliberately does **not** do

- It does not replace `main.py`, `ops.run_source`, or any adapter.
- It does not add Playwright, HTTPX, or PyMuPDF.
- It does not add Crawlee to the Vercel serverless bundle.
- It does not change `collect.yml` yet.
- It does not add browser impersonation, stealth, or challenge handling.
- It does not change `reference_number`, database columns, or the API.

---

## 5. Acceptance criteria

- Full existing test suite green under the chosen dependency option.
- New tests green and offline by default.
- Offline Crawlee run of one adapter produces the same opportunities as
  the existing CLI run.
- No source is crawled twice; no duplicate storage writes.
- `var/crawlee/` is ignored by git.
- A short run report shows found/created/updated/failed per adapter and
  Crawlee's final statistics.

---

## 6. Approval questions

1. **Dependency path:** A (Crawlee 1.11.5 + Pydantic 2.11+), B (Crawlee
   0.6.5, keep 2.9.2), C (isolated environment), or D (defer)?
2. **Spike scope:** source-level scheduler first (recommended), or go
   straight to detail-page URLs?
3. **Workflow:** keep the spike opt-in only, or wire it into
   `collect.yml` after it passes?

---

## 7. Implementation report (2026-12-11)

Approved decisions: option **A** (Crawlee 1.11.5 + Pydantic upgrade),
**source-level scheduler**, CI wiring deferred.

### Files added

```
collector/crawl/__init__.py
collector/crawl/runner.py
scripts/crawl_with_crawlee.py
collector/tests/test_crawl_runner.py
```

### Files changed

```
collector/requirements.txt   # pydantic>=2.11,<3 + crawlee==1.11.5
.gitignore                   # var/crawlee/
```

No adapter, model, API, database, frontend, `main.py`, or workflow file
was modified.

### Behaviour

- One Crawlee `Request` per source; the adapter key travels in the
  request label (`source:<key>`), which the handler validates.
- `BasicCrawler` runs with concurrency 1, no retries
  (`max_request_retries=0`), no session rotation, no block bypass, no
  Crawlee HTTP/robots handling.
- Each handler runs `ops.run_source` in a worker thread, which opens
  and closes its own storage connection. The compliance gate and the
  existing adapter retry policy are untouched.
- A compliance refusal is recorded as `refused` and does not stop the
  remaining sources.
- Crawlee queue/state defaults to `var/crawlee/` and is purged each run
  unless `--resume-queue` is passed.

### Verification

- `pytest -c pytest.ini --rootdir .`: **673 passed, 36 deselected**
  (664 baseline + 9 new), ~91 s.
- `ruff check collector scripts`: clean; `compileall`: clean.
- `pip check`: no broken requirements.
- CLI dry run prints the planned request; an offline `ppra_epms` run
  collected 100 opportunities into a temporary DB and reported
  `finished 1, failed 0`.
- Local Pydantic resolved to 2.14.4. The root/Vercel
  `requirements.txt` still pins 2.9.2 and was not changed.

### Known limits

- Sequential runs only; the module owns one process-wide Crawlee event
  manager/session pool.
- Documents, detail pages, and AI tuning are out of scope for this
  spike.
- A local full-suite run from the wrong directory (without
  `pytest.ini`) exercised the live-network tests and revealed an
  unrelated latent bug in `punjab_eproc.chrome_fetch_fallback`
  (`html` may be `None`). Fixed separately on 2026-12-11; see
  `CRAWLER_LIVE_VALIDATION.md`.

