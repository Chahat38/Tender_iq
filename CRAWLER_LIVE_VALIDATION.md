# Crawlee live validation & Punjab fallback fix

Date: 2026-12-11 (updated 2026-12-12 for the process-isolated runner)
Branch: `main` (latest commit `6f40ead`)
Status: **validation complete, fix applied, runner hardened, nothing
committed or pushed.**

> The live comparison in sections 1-3 ran against the first version of
the runner, which used a worker **thread**. The runner now uses one
**child process per source**. Sections 5a-5c describe the current
implementation; the measured collection results below are still valid
because the adapter, the request sequence and the politeness delay did
not change.

Scope: validate the opt-in Crawlee scheduler against the existing
sequential crawler for **one** approved source (`ppra_epms`), and fix
the unrelated `punjab_eproc.chrome_fetch_fallback` crash. No workflow,
schema, model, API, frontend, or adapter rewrite.

---

## 1. Pre-flight audit (all conditions met)

| # | Condition | Evidence |
|---|-----------|----------|
| 1 | Crawlee only schedules requests | `collector/crawl/runner.py` uses `BasicCrawler` with one `Request` per source; the handler starts `crawl.worker.worker_entry` in a child process, which calls `ops.run_source`. Crawlee performs no HTTP. |
| 2 | All traffic through the compliant client | The handler only calls the adapter, which fetches via `PoliteClient` (`http_client.py`). |
| 3 | Compliance gate active | `ops.run_source` calls `enforce_compliance(source_row)` **before** `adapter.run`. `ppra_epms` row: `active=1, terms_checked=1, requires_authentication=0, robots_allowed=1`. |
| 4 | Concurrency pinned to 1 | `ConcurrencySettings(min=1, max=1, desired=1)`. |
| 5 | Retries unchanged | Crawlee `max_request_retries=0`; retries stay in `PoliteClient` / adapters. |
| 6 | Storage isolated | the child process calls `run_one_source`, which opens/closes its own `open_storage(db_path)`; no connection crosses a thread or process boundary. |
| 7 | Adapter safe for live use | `ppra_epms` = public EPMS pages, no login/CAPTCHA, robots.txt 404 → no restrictions, terms checked. |

One guard worth stating: `open_storage()` ignores `db_path` when
`DATABASE_URL` is set. `DATABASE_URL` and `TENDERSCOUT_DB_PATH` were
explicitly unset for every run below, so only the isolated SQLite
copies were written.

---

## 2. Isolation setup

- Real local DBs (never written): `collector/tenderscout.db`,
  `var/tenderscout.db` — both `2838` opportunities, max fetch-log id `15`.
- Backup: `var/backups/tenderscout-20261211-221040.db`.
- Two byte-identical seeded copies (SQLite backup API):
  - `var/validation/sequential/tenderscout.db`
  - `var/validation/crawlee/tenderscout.db`
  - Each: `2838` opportunities, `1280` PPRA EPMS, `15` fetch logs, max id `5052`.
- Dedicated Crawlee queue/state: `var/validation/crawlee/state`
  (the default `var/crawlee/` was never created).
- Contact identity: `CONTACT_EMAIL=collector@tenderscout.local`
  (the same value the CI workflow uses).

Reproduction:

```powershell
$env:DATABASE_URL = $null
$env:TENDERSCOUT_DB_PATH = $null
$env:CONTACT_EMAIL = "collector@tenderscout.local"

python collector/main.py --adapter ppra_epms `
  --db var/validation/sequential/tenderscout.db

python scripts/crawl_with_crawlee.py --adapter ppra_epms `
  --db var/validation/crawlee/tenderscout.db `
  --storage-dir var/validation/crawlee/state
```

The two live runs were executed **one after the other**, never
concurrently, to keep load on the source polite.

---

## 3. Comparison

Both runs used the same adapter, source, `since=None`, no detail
enrichment, and the same seeded starting state.

| Metric | Sequential (`main.py`) | Crawlee runner | Difference |
|---|---:|---:|---:|
| Source pages / requests | not separately instrumented; identical adapter pagination | not separately instrumented | n/a |
| Found | 2250 | 2250 | 0 |
| Created | 970 | 970 | 0 |
| Existing matched (`updated` + `unchanged`) | 1280 (49 + 1231) | 1280 (49 + 1231) | 0 |
| Failed | 0 | 0 | 0 |
| Duplicate external IDs in PPRA set | 0 | 0 | 0 |
| Compliance refusals | 0 | 0 | 0 |
| Adapter fetch window | 182.1 s | 138.7 s | −43.4 s |
| Total wall clock | 210.4 s | 140.2 s | −70.2 s |
| Raw opportunity rows after run | 3808 | 3808 | 0 |
| Primary opportunity rows after run | 3548 | 3571 | +23 |

### Data-level parity (2250 common external IDs)

- Sequential-only records: **0**; Crawlee-only records: **0**.
- Field mismatches on the common set: **0** for `title`, `organization`,
  `reference_number`, `published_at`, `deadline`, `location`,
  `province`, `sector`, `category`, `department`, `procurement_type`,
  `source_url`.
- `reference_number`: all non-null values are strings; **2 null** in
  both sets (the source's own placeholders), identical IDs.
- `deadline`: **0 null**, **0 mismatches**.
- Official links: **2250/2250** use
  `https://epms.ppra.gov.pk/public/tenders/tender-details/<id>`;
  **0 bad URLs**.
- Duplicate `external_id` values inside the PPRA set: **0** in both.

### Findings

- The crawl itself is **identical**: same 2250 tenders, same 970 new,
  same 49 updated, same 1231 unchanged, same field values, links,
  closing dates and reference numbers.
- The only DB-level difference is the primary/duplicate count
  (`3548` vs `3571`): the sequential `main.py` path additionally runs
  the post-crawl dedup stage (`23` groups, `260` rows marked
  non-primary). At the time of this measurement the Crawlee runner
  scheduled only `run_source`; the post-source stages are available
  today (section 6). Raw rows are identical (`3808`).
- The runtime difference is not a scheduler feature: both runs made
  the same request sequence through the same adapter and 2.5 s
  politeness delay. Treat the 43 s gap as normal network/server
  variance between two runs ~4 minutes apart.
- No meaningful difference required any adapter change. None was made.

---

## 4. Punjab `chrome_fetch_fallback` fix (separate change)

File: `collector/adapters/punjab_eproc.py`

### Root cause

`subprocess.run(..., text=True)` decoded Chrome's UTF-8 DOM with the
platform encoding (`cp1252` on Windows). A byte undefined in cp1252
(`0x9d`) raised `UnicodeDecodeError` inside subprocess's stdout reader
thread. `run()` did not propagate it, but `completed.stdout` was left
as `None`, so `html.strip()` crashed with `AttributeError`.

The DOM contents were the trigger; the unsafe handling of `None` was
the bug.

### Meaning of each result

- `None` → no stdout captured (reader/transport failure).
- `""` → the process produced no output.
- whitespace-only → the process produced no DOM.

All three mean **no usable DOM**, and all three now return `None`. The
caller (`_fetch_html`) already converts `None` into a `RuntimeError`,
so a failed browser fetch stays a failure and is never stored as an
empty page.

### Change

- Decode explicitly as UTF-8 with `errors="replace"` so the reader
  thread cannot die on the Windows locale.
- Guard with `if not html or not html.strip():`.
- Log the Chrome exit code alongside stderr for diagnosis.
- Docstring records the `None`/empty/whitespace contract.

Preserved: Chrome is still only tried **after** a polite direct fetch
fails; the fallback and compliance behaviour are unchanged.

### Tests

Added to `collector/tests/test_punjab_eproc.py`:

- `None` stdout → `None`, warning logged.
- Empty stdout → `None`.
- Whitespace-only stdout → `None`.
- `subprocess.run` is called with `encoding="utf-8"` and
  `errors="replace"`.

Results: module `23 passed`; full offline suite
**677 passed, 36 deselected**; `ruff check collector scripts` clean.

---

## 5. Safety confirmations

- `collect.yml` and every other workflow file: **unchanged**.
- Crawlee remains **opt-in**; `collector/main.py` and CI still use the
  existing sequential path.
- No adapter, model, schema, API, or frontend change for the validation.
- Real DBs untouched: `collector/tenderscout.db` and
  `var/tenderscout.db` still show `2838` opportunities, max fetch-log
  id `15`, and their original modification times.
- Default `var/crawlee/` not created; all queue state stayed under the
  isolated `--storage-dir`.
- Nothing committed or pushed.

## 5a. Current runner implementation (process-isolated)

This section replaces the thread-based description used during the
first live run.

- `runner._run_source_process` starts one `spawn` child per source with
a one-way pipe. The child runs `crawl.worker.worker_entry`.
- The child owns its `Storage` connection for its whole life, so no
connection is shared between threads or processes.
- `worker_entry` calls `os.setsid()` on POSIX before any work. A timed
out worker can therefore be killed with `killpg` on its own group;
the caller's group is never signalled.
- Windows kills the worker with `taskkill /PID <pid> /T /F`, which is
scoped to that one process tree. No image name or other PID is
targeted.
- The result read is bounded by the per-source deadline. A reader
thread does the blocking `recv`, and the parent joins it only until the
deadline. A partial pickle therefore cannot stall the parent.
- On timeout the parent terminates the tree, joins the abandoned reader
for a bounded grace, closes the pipe and closes the process handle. The
worker is reaped either way.
- The child sends plain dictionaries. A crash sends the exception text
and full traceback; the parent keeps both in the summary (`traceback`
key) and logs them. A child that dies without sending a result reports
its exit code.
- The child imports no Crawlee code and no adapter other than the one it
was given; `crawl.stages` is imported only when post-source stages are
enabled.
- The default database path is `collector/tenderscout.db` (or
`$TENDERSCOUT_DB_PATH`), the same default as `collector/main.py`.
- An empty adapter selection raises `ValueError`; a queue that finishes
without running a planned source is reported under `unfinished` and
exits with code 1.

## 5b. Review findings F1-F9

| # | Fix | Regression test |
|---|---|---|
| F1 | deadline-bounded pipe read; timeout terminates, releases the reader, closes the pipe | `test_crawl_hardening.py::test_partial_pipe_message_does_not_block_past_deadline`, `test_timeout_cleanup_releases_reader_and_closes_pipe` |
| F2 | POSIX worker owns its process group; Windows kills only the worker tree | `test_worker_becomes_session_leader_on_posix`, `test_worker_does_not_setsid_on_windows`, `test_posix_termination_signals_the_worker_group_only`, `test_windows_taskkill_targets_only_the_worker_tree` |
| F3 | child exit code and traceback kept in the summary | `test_child_traceback_is_preserved`, `test_child_exit_code_is_preserved` |
| F4 | no Crawlee, no extra adapter, no stage modules in the child import | `test_worker_import_stays_light` |
| F5 | default database path matches `main.py` | `test_cli_default_db_matches_sequential_collector` |
| F6 | SQLite-only stages rejected before collection, programmatic calls included | `test_programmatic_crawl_rejects_postgres_prune_before_collection` |
| F7 | `enrich_limit` validated in `run_one_source` as well as `crawl` | `test_run_one_source_rejects_negative_enrich_limit` |
| F8 | this document and `CRAWLER_AUDIT.md` describe the process runner | n/a (documentation) |
| F9 | empty selection is a usage error; an empty queue is a failure | `test_crawl_rejects_empty_adapter_selection`, `test_empty_queue_is_reported_as_unfinished` |

## 5c. Audit remediation (N1-N7)

| # | Change | Regression test |
|---|---|---|
| N1 | a compliance refusal outranks an unfinished source in the exit code (3, not 1) | `test_exit_code_refusal_outranks_unfinished` |
| N2 | a worker that dies after sending its result keeps its counts but is marked `shutdown=abnormal` with a warning, and the run exits 1 | `test_abnormal_exit_after_result_is_reported`, `test_exit_code_fails_on_abnormal_shutdown` |
| N3 | the three stale statements above are corrected | n/a (documentation) |
| N4 | `HANDLER_TIMEOUT_GRACE` is derived from `WORKER_CLEANUP_MARGIN`, and `_handler_timeout_for` enforces the margin | `test_cleanup_margin_exceeds_worker_cleanup`, `test_handler_timeout_guard_rejects_a_short_grace` |
| N5 | the unreachable empty-request branch in `crawl` is removed (empty selections and unknown adapters already raise) | `test_crawl_rejects_empty_adapter_selection`, `test_build_requests_rejects_unknown_adapter` |
| N6 | refusal + unfinished is covered; the existing exit-code tests are unchanged | `test_exit_code_refusal_outranks_unfinished` |
| N7 | a report with no planned source, or planned sources with no summary and no `unfinished` marker, exits 1 | `test_exit_code_rejects_empty_or_inconsistent_report` |

### POSIX verification status

`collector/tests/test_crawl_posix.py` starts real `spawn` children and a
real `sleep` grandchild to test `setsid`, `killpg` cleanup and a stalled
POSIX pipe. The tests skip on Windows. They were written on a Windows
host with no WSL, Docker or other Linux runtime available, so they have
**not been executed on a POSIX system yet**. POSIX cleanup stays
unverified until they run on Linux CI.

## 5d. Interrupted runs (Ctrl+C)

`scripts/crawl_with_crawlee.py` turns the first Ctrl+C into a stop event
that the parent checks while it waits for a source. The crawl runs in a
worker thread, so the **main** thread keeps the SIGINT handler. That is
required: asyncio takes ownership of `signal.set_wakeup_fd` when its loop
owns SIGINT, and `BasicCrawler.run` replaces the Python handler with one
that only cancels its own task and then returns normally. A wakeup-fd
watcher and a plain handler both fail in the main thread (measured).

What a stop does:

- The active source is terminated at once through the existing
  `_terminate` path (Windows `taskkill /PID <pid> /T /F`, POSIX `killpg`
  on the worker's own group). The parent no longer waits for the source
  deadline.
- **Every** post-crawl stage is skipped: no taxonomy backfill, no final
  prune and no document download. `report["interrupted"]` is `True` and
  `report["post_crawl"]` stays `None`.
- Collected data stays committed. A killed source's open transaction is
  rolled back by SQLite/Postgres as usual, and no final prune runs.
- The CLI exits with code **130**, never 0, for an interrupted run.
- A second Ctrl+C raises `KeyboardInterrupt` in the main thread, so an
  operator can always force an exit. Cleanup is never duplicated: the
  stop event is a plain `threading.Event`.
- The per-source deadline is unchanged and still ends a source when no
  signal arrives.

Queue state: an interrupted run can leave the Crawlee request queue
partly processed. The next run purges that queue at start
(`purge_request_queue=True`), so every selected source is re-checked from
the beginning. To keep the pending requests of the interrupted run
instead, pass `--resume-queue`; it is rejected together with
post-processing stages, because dedup/AI/alerts/prune need a complete,
ordered queue.

Measured on Windows: 1-minute deadline, SIGINT after 1.0 s, exit `130`
after **2.26 s** with post-crawl skipped. The same stop event is used on
POSIX, but `killpg` on cancel has **not** been run on Linux yet.

## 6. Open items

- Decide whether to wire the Crawlee runner into `collect.yml` after
  reviewing this report (not done here).
- Validation artifacts remain under `var/validation/` and the backup
  under `var/backups/` for inspection; they are local only.
- The per-source stages (dedup / AI / alerts / prune) and the
  post-queue stages (taxonomy / final prune / documents) now run from
  `collector/crawl/stages.py` when `--post-processing` or
  `--production-lifecycle` is passed. A plain run still stops after
  `run_source`, matching the old default.

---

## 7. Final review addendum (2026-12-11)

No additional live requests were made.

### `is_primary` delta fully attributed to dedup

| DB | raw rows | primary | non-primary | duplicate groups |
|---|---:|---:|---:|---:|
| Seed (backup) | 2838 | 2601 | 237 | 237 |
| Sequential after crawl + dedup | 3808 | 3548 | 260 | 260 |
| Crawlee after crawl (before dedup) | 3808 | 3571 | 237 | 237 |

The seed already carried 237 pre-existing duplicate groups. The
sequential path added exactly **23** new groups, matching its
`merged 23` report; the Crawlee copy added **zero**. Every group has
exactly one primary row in all three databases. No rows were deleted.

### Dedup-stage parity on the Crawlee database

Running the production stage directly (`python collector/main.py
--dedup-only --db var/validation/crawlee/tenderscout.db`) returned
`examined 3334, merged 23, queued 14` — the same result as the
sequential run. After that stage:

- raw rows: `3808` vs `3808`
- primary rows: `3548` vs `3548`
- duplicate groups: `260` vs `260`
- group memberships (compared by `external_id`): identical
- `is_primary` mismatches: **0**
- `source_count` mismatches: **0**

This confirms `dedup.run(storage)` is storage-agnostic, idempotent,
and can be invoked unchanged on a Crawlee-produced database. The
Crawlee validation artifact was deduped during this check, so it now
matches the sequential state.

### Opt-in and isolation re-checked

- No production module imports `crawl.runner`; only
  `scripts/crawl_with_crawlee.py` and its tests do.
- No workflow file references Crawlee; `collect.yml` is unchanged.
- `var/crawlee/` was never created; queue state stayed under
  `var/validation/crawlee/state/`.
- `collector/tenderscout.db` and `var/tenderscout.db` remain at `2838`
  rows / max fetch-log id `15`, with their original modification times.
- Offline suite: **677 passed, 36 deselected**; `ruff` clean;
  Punjab + Crawlee modules: **32 passed**.

### Caveat on production parity

`collect.yml` calls `collector/main.py` once per adapter, and each
invocation runs `run_source` → dedup → AI → alerts → optional
`--prune-expired`. To match production exactly, pass
`--production-lifecycle` (or `--post-processing` plus the wanted
post-queue stages): the Crawlee runner then runs the same functions in
`collector/crawl/stages.py`, in the same order. The offline parity tests
in `collector/tests/test_crawl_stages.py` compare the resulting database
state and require equality.
