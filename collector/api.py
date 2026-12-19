"""Read-only HTTP API over the TenderScout database (Stage 6).

FastAPI application exposing the collected opportunities as JSON. The
API performs only SELECT-style reads through :mod:`storage` and
:mod:`search`; there are no write endpoints, so the collector CLI and
cron workflow remain the only writers.

Run it from the repository root::

    python collector/api.py --port 8000
    # equivalent: python -m uvicorn api:app --app-dir collector

Endpoints:

* ``GET /`` -- service descriptor with endpoint links,
* ``GET /health`` -- liveness probe with coarse row counts,
* ``GET /sources`` -- registered procurement sources,
* ``GET /locations`` -- distinct locations for the city filter,
* ``GET /categories`` -- distinct categories for the category filter,
* ``GET /provinces`` -- distinct provinces for the province filter,
* ``GET /procurement_types`` -- distinct procurement types for the
  filter,
* ``GET /facets`` -- every filter's options under the other active
  filters, so the UI never offers an impossible combination,
* ``GET /opportunities`` -- newest-first page of opportunities
  (non-duplicate rows by default; ``sort`` can page by closing deadline),
* ``POST /opportunities/query`` -- same, with a JSON body for
  tri-state deadline filtering,
* ``GET /opportunities/{opportunity_id}`` -- one opportunity with
  documents and update history,
* ``GET /opportunities/{opportunity_id}/duplicates`` -- the same notice
  as found on other sources,
* ``GET /opportunities/{opportunity_id}/analysis`` -- the AI analysis
  of one opportunity,
* ``POST /ai/{analyze,dedup,rfp}`` -- optional LLM assistance
  (OpenAI-compatible, Grok works) for summaries, duplicate
  verification and RFP/bid document drafts,
* ``GET /notifications`` -- "new tenders" and "closing soon" buckets,
* ``GET /search?q=...`` -- FTS5 full-text search (same strict query
  translation and bm25 ranking as the CLI),
* ``GET /alerts?user_id=...`` -- user-facing alerts (newest first),
* ``GET /matches?user_id=...`` -- per-user relevance matches.

Errors: unknown ids answer 404, invalid parameters answer 422, a
SQLite build without FTS5 makes ``/search`` answer 503 (every other
endpoint keeps working), database failures answer 500 without leaking
SQL or file paths, and exceeding the per-IP budget answers 429 with a
``Retry-After`` header (``TENDERSCOUT_RATE_LIMIT`` requests per
minute, default 300, 0 disables). Every response carries
``X-Content-Type-Options: nosniff``, ``X-Frame-Options: DENY`` and
``Referrer-Policy: no-referrer``. Internal columns (``raw_content``,
``storage_path``, dedup columns) never appear in responses.

The database path defaults to ``$TENDERSCOUT_DB_PATH`` or
``collector/tenderscout.db`` (resolved relative to this file, so the
server can be started from any working directory).
"""

from __future__ import annotationsimport hmacimport jsonimport loggingimport mimetypesimport osimport sqlite3import sysimport threadingimport timefrom collections.abc import AsyncIteratorfrom contextlib import asynccontextmanagerfrom dataclasses import replacefrom datetime import datetime, timedelta, timezonefrom pathlib import Pathfrom typing import Any, Literal, Unionfrom fastapi import FastAPI, HTTPException, Path as FastAPIPath, Query, Requestfrom fastapi.middleware.cors import CORSMiddlewarefrom fastapi.responses import FileResponse, JSONResponse, RedirectResponsefrom pydantic import BaseModel, Field, field_validator_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from analysis.config import AnalysisSettings  # noqa: E402from analysis.discover import DiscoveryError  # noqa: E402from analysis.fetch_service import (  # noqa: E402    FETCH_RUN_STALE_SECONDS,    fetch_document_for_run as fetch_document_service,    finish_fetch as finish_fetch_service,    start_fetch as start_fetch_service,)from analysis.jobs import AnalysisJobs  # noqa: E402from analysis.pipeline import (  # noqa: E402    analyze_opportunity as analyze_opportunity_service,    tender_chat as tender_chat_service,  # noqa: E402)from analysis.session import default_session_manager  # noqa: E402from documents import DOCUMENTS_DIR, resolve_document_path  # noqa: E402from registry import SOURCE_CATALOG, SOURCE_REGISTRY  # noqa: E402from search import SearchIndex  # noqa: E402from storage import NULL_DEADLINE_FILTER, Storage  # noqa: E402from storage_postgres import PostgresStorage  # noqa: E402from taxonomy import (  # noqa: E402    SECTOR_LABELS,    all_cities,    cities_for_province,    find_city,    normalize_province,    provinces_for_filter,)logger = logging.getLogger(__name__)

#: Hard cap on rows per page, shared with the FTS5 search layer so both
#: read paths behave the same way.
_API_LIMIT_MAX = 200

#: Human-facing web app. Browsers that hit the bare API root are sent
#: here instead of being shown raw JSON (machine clients still get the
#: JSON service descriptor). Override with ``TENDERSCOUT_WEB_URL``.
_WEB_APP_URL = os.environ.get(
    "TENDERSCOUT_WEB_URL", "https://tenderscout-ai.vercel.app"
)


class FtsUnavailableError(RuntimeError):
    """The SQLite build has no FTS5 support; ``/search`` answers 503."""


# ----------------------------------------------------------------------
# response models
# ----------------------------------------------------------------------


class SourceOut(BaseModel):
    """One registered procurement source and its latest health."""

    id: int
    name: str
    adapter_type: str
    source_kind: str | None = None
    active: int
    robots_allowed: int | None = None
    terms_checked: int | None = None
    requires_authentication: int | None = None
    crawl_frequency: str | None = None
    last_crawled_at: str | None = None
    last_success_at: str | None = None
    base_url: str | None = None
    last_status: str | None = None
    consecutive_failures: int | None = None
    opportunity_count: int = 0
    last_error: str | None = None


class CoverageOut(BaseModel):
    """One entry in the requested-source coverage matrix."""

    key: str
    requested_name: str
    source_name: str | None = None
    status: str
    url: str | None = None
    note: str
    source_id: int | None = None
    last_crawled_at: str | None = None
    last_success_at: str | None = None
    opportunity_count: int | None = None
    last_error: str | None = None


class DocumentPreviewOut(BaseModel):
    """A document link shown in the list view (no file, no download state).

    Only what the table needs to render a button: where the document lives
    and what to call it.
    """

    url: str
    filename: str | None = None


class OpportunityOut(BaseModel):
    """Source-recorded fields of one opportunity.

    ``raw_content`` and the internal dedup columns (``is_primary``,
    ``duplicate_group_id``) are deliberately not exposed. Datetime-ish
    columns are returned as ISO-8601 strings exactly as stored.

    ``documents`` carries at most the first three document links and
    ``document_count`` the full number, so a list row can show the real
    document links instead of the tender page. Both are additive: a row
    without documents answers ``[]`` and ``0``.
    """

    id: int
    source_id: int
    external_id: str
    reference_number: str | None = None
    title: str | None = None
    organization: str | None = None
    description: str | None = None
    source_url: str
    published_at: str | None = None
    deadline: str | None = None
    location: str | None = None
    province: str | None = None
    category: str | None = None
    sector: str | None = None
    secondary_sector: str | None = None
    sector_source: str | None = None
    sector_confidence: float | None = None
    department: str | None = None
    procurement_type: str | None = None
    content_hash: str
    first_seen_at: str
    last_seen_at: str
    last_verified_at: str
    documents: list[DocumentPreviewOut] = Field(default_factory=list)
    document_count: int = 0


class DocumentOut(BaseModel):
    """One document attached to an opportunity.

    ``storage_path`` and the raw bytes are never exposed; the extraction
    columns say how the text was read (text layer or OCR) and how many
    pages it covered.
    """

    id: int
    url: str
    filename: str | None = None
    mime_type: str | None = None
    byte_size: int | None = None
    content_hash: str | None = None
    fetched_at: str | None = None
    extraction_status: str | None = None
    extraction_method: str | None = None
    page_count: int | None = None
    ocr_pages: int | None = None
    ocr_confidence: float | None = None
    access_status: str | None = None
    access_reason: str | None = None
    warnings: list[str] = Field(default_factory=list)
    duplicate_of: str | None = None
    #: True when the collector holds a local copy under the documents root.
    stored: bool = False


class UpdateOut(BaseModel):
    """One recorded field change of an opportunity."""

    id: int
    field: str
    old_value: str | None = None
    new_value: str | None = None
    detected_at: str
    update_type: str


class FetchedDetailOut(BaseModel):
    """One label/value detail read from the tender's own source page."""

    label: str
    value: str
    source_url: str | None = None
    fetched_at: str


class ExtractedFieldOut(BaseModel):
    """One value read from a document, with its evidence."""

    field_name: str
    value: str | None = None
    page: int | None = None
    source_sentence: str | None = None
    method: str = "rule"
    confidence: float | None = None


class SectorCorrectionIn(BaseModel):
    """Body of the "wrong industry" correction.

    The app has no sign-in layer yet, so the caller supplies the user id
    it is acting for; the correction row records it for the weekly
    labelled-data export.
    """

    user_id: str = Field(..., min_length=1, max_length=128)
    sector: str = Field(..., min_length=1, max_length=80)


class PreferencesIn(BaseModel):
    """Saved browse filters that the alert worker must also apply."""

    sectors: list[str] = Field(default_factory=list, max_length=50)
    source_ids: list[int] = Field(default_factory=list, max_length=100)
    buyers: list[str] = Field(default_factory=list, max_length=50)


class OpportunityDetailOut(OpportunityOut):
    """One opportunity plus its documents and update history."""

    documents: list[DocumentOut] = Field(default_factory=list)
    updates: list[UpdateOut] = Field(default_factory=list)
    extracted_fields: list[ExtractedFieldOut] = Field(default_factory=list)
    fetched_details: list[FetchedDetailOut] = Field(default_factory=list)


class DuplicateOut(BaseModel):
    """A sibling listing of the same tender notice on another source."""

    id: int
    source_id: int
    source_name: str | None = None
    title: str | None = None
    organization: str | None = None
    deadline: str | None = None
    source_url: str | None = None
    is_primary: bool = False


class NotificationsOut(BaseModel):
    """Notification buckets the UI turns into alert cards."""

    generated_at: str
    window_days: int
    new_tenders: list[OpportunityOut]
    new_total: int
    closing_soon: list[OpportunityOut]
    closing_total: int


class TenderAnalysisRequest(BaseModel):
    """Start one selected-tender analysis."""

    force: bool = Field(
        False, description="Ignore a cached result for the same source material."
    )


class TenderChatRequest(BaseModel):
    """One question about a selected tender."""

    question: str = Field(..., min_length=2, max_length=2000)
    user_id: str | None = Field(
        None,
        max_length=128,
        description="Optional device/user id for separate chat history.",
    )


class TenderFetchRequest(BaseModel):
    """Start the staged fetch for one tender."""

    force: bool = Field(False, description="Ignore the 10-minute cache.")


class TenderFetchDocumentRequest(BaseModel):
    """Fetch one candidate file of an active fetch run."""

    run_id: str = Field(..., min_length=1, max_length=128)
    candidate_index: int = Field(..., ge=0)


class TenderFetchFinishRequest(BaseModel):
    """Index and analyze the saved documents of one fetch run."""

    run_id: str = Field(..., min_length=1, max_length=128)


class AnalysisOut(BaseModel):
    """AI analysis of one opportunity (``opportunity_ai`` row).

    List columns are stored as JSON text by the collector and decoded
    here; malformed JSON answers an empty list instead of a 500.
    """

    opportunity_id: int
    category: str | None = None
    subcategory: str | None = None
    keywords: list[str] = Field(default_factory=list)
    procurement_type: str | None = None
    requirements: list[str] = Field(default_factory=list)
    date_conflicts: list[str] = Field(default_factory=list)
    prompt_version: str | None = None
    created_at: str

    @field_validator("keywords", "requirements", "date_conflicts", mode="before")
    @classmethod
    def _decode_json_list(cls, value: Any) -> list[Any]:
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except ValueError:
                return []
            return parsed if isinstance(parsed, list) else []
        return list(value or [])


class AlertOut(BaseModel):
    """One user-facing alert (``alerts`` row)."""

    id: str
    user_id: str
    opportunity_id: int
    type: str
    title: str
    body: str | None = None
    channel: str = "in_app"
    created_at: str
    read_at: str | None = None


class MatchOut(BaseModel):
    """One (opportunity, user) relevance score."""

    id: str
    opportunity_id: int
    user_id: str
    relevance_score: int
    level: str
    reasons: list[str] = Field(default_factory=list)
    prompt_version: str | None = None
    model: str | None = None
    created_at: str
    updated_at: str

    @field_validator("reasons", mode="before")
    @classmethod
    def _decode_reasons(cls, value: Any) -> list[Any]:
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except ValueError:
                return []
            return parsed if isinstance(parsed, list) else []
        return list(value or [])


class FacetsOut(BaseModel):
    """Filter options that still have matches under the other filters.

    ``counts`` maps each facet key to a value -> number of matching rows
    (locations are keyed by the canonical city name shown in the UI).
    """

    provinces: list[str]
    locations: list[str]
    categories: list[str]
    sectors: list[str]
    departments: list[str]
    procurement_types: list[str]
    source_ids: list[int]
    counts: dict[str, dict[str, int]] = Field(default_factory=dict)


class OpportunityPage(BaseModel):
    """One page of opportunities with paging metadata."""

    total: int = Field(
        description="Number of opportunities matching the filters "
        "(independent of limit/offset)."
    )
    limit: int
    offset: int
    opportunities: list[OpportunityOut]


class SearchHitOut(BaseModel):
    """One ranked full-text search hit (bm25; lower rank = better)."""

    opportunity_id: int
    external_id: str
    source_id: int
    title: str | None = None
    organization: str | None = None
    snippet: str | None = None
    deadline: str | None = None
    location: str | None = None
    category: str | None = None
    procurement_type: str | None = None
    reference_number: str | None = None
    source_url: str
    rank: float


class SearchPage(BaseModel):
    """One page of search hits with paging metadata."""

    query: str
    total: int = Field(
        description="Total matches for the query (independent of limit/offset)."
    )
    limit: int
    offset: int
    results: list[SearchHitOut]


class OpportunityFilter(BaseModel):
    """JSON body for ``POST /opportunities/query``.

    ``deadline_after`` is tri-state, which a GET query string cannot
    express: ``null`` (default) applies no lower bound and keeps rows
    without a deadline, ``false`` hides rows without a deadline, and a
    datetime keeps only rows with a strictly later deadline.
    """

    limit: int = Field(20, ge=0, le=_API_LIMIT_MAX)
    offset: int = Field(0, ge=0)
    source_id: int | None = Field(None, ge=1)
    source_kind: list[Literal["government", "corporate"]] = Field(
        default_factory=list,
        description="Only sources of these kinds: government portals or "
        "state-owned enterprises publishing their own tenders. Empty "
        "means every source.",
    )
    location: str | None = Field(
        None,
        max_length=120,
        description="Keep rows whose location contains this text "
        "(case-insensitive substring; scraped locations are free text).",
    )
    category: str | None = Field(
        None,
        max_length=120,
        description="Keep rows whose stored category equals this value "
        "case-insensitively (use /categories for valid values).",
    )
    organization: str | None = Field(
        None,
        max_length=160,
        description="Keep rows whose organization contains this text "
        "(case-insensitive substring).",
    )
    province: str | None = Field(
        None,
        max_length=60,
        description="Keep rows whose stored province equals this value "
        "case-insensitively (use /provinces for valid values).",
    )
    sector: str | None = Field(
        None,
        max_length=80,
        description="Keep rows whose stored sector equals this value "
        "case-insensitively (use /sectors for valid values).",
    )
    department: str | None = Field(
        None,
        max_length=80,
        description="Keep rows whose stored department equals this value "
        "case-insensitively (use /departments for valid values).",
    )
    deadline_from: str | None = Field(
        None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Only deadlines on or after this date (YYYY-MM-DD, "
        "inclusive on the deadline's Pakistan-local date; undated rows drop out).",
    )
    deadline_to: str | None = Field(
        None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Only deadlines on or before this date (YYYY-MM-DD, "
        "inclusive; undated rows drop out).",
    )
    deadline_before: datetime | None = Field(
        None,
        description="Only rows with a deadline strictly before this ISO datetime.",
    )
    deadline_after: Union[Literal[False], datetime, None] = Field(
        None,
        description="false hides rows without a deadline; null keeps them; "
        "a datetime keeps only later deadlines.",
    )
    procurement_type: str | None = Field(
        None,
        max_length=80,
        description="Keep rows whose stored procurement type equals this "
        "value case-insensitively (use /procurement_types for valid values).",
    )
    exclude: str | None = Field(
        None,
        max_length=700,
        description="Comma-separated words to hide (max 10); the buyer "
        "name is never read.",
    )
    status: Literal["open", "closing", "closed"] | None = Field(
        None,
        description="open = no deadline or future; closing = next 7 "
        "days; closed = deadline passed.",
    )
    buyer: str | None = Field(
        None,
        max_length=160,
        description="Buyer typeahead: substring on the organization name.",
    )
    sort: Literal["newest", "closing"] = Field(
        "newest",
        description="newest = insertion order (default); "
        "closing = soonest deadline first, undated rows last.",
    )
    include_duplicates: bool = Field(
        False,
        description="By default one row per tender notice (the same notice "
        "posted on several sources collapses to the primary listing). "
        "Set true to include every duplicate row.",
    )

    @field_validator("deadline_after")
    @classmethod
    def _reject_true(cls, value: Any) -> Any:
        """Reject ``true`` explicitly (it would otherwise read as a datetime)."""
        if value is True:
            raise ValueError("deadline_after must be a datetime, false or null")
        return value


def _default_db_path() -> str:
    """Database path from the environment, or the collector default."""
    return os.environ.get(
        "TENDERSCOUT_DB_PATH",
        str(Path(__file__).resolve().parent / "tenderscout.db"),
    )


def _json_object(value: Any) -> dict[str, Any]:
    """Decode a stored JSON object; malformed or missing data is empty."""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _warnings_list(value: Any) -> list[str]:
    """Decode stored document warnings (JSON list or plain text)."""
    if isinstance(value, list):
        return [str(item) for item in value if item]
    if not value:
        return []
    try:
        parsed = json.loads(str(value))
    except ValueError:
        return [str(value)]
    if isinstance(parsed, list):
        return [str(item) for item in parsed if item]
    return [str(parsed)]


def create_app(db_path: str | Path | None = None) -> FastAPI:
    """Build the read-only API application for one database.

    ``db_path=None`` uses ``$TENDERSCOUT_DB_PATH`` or
    ``collector/tenderscout.db``. The storage handle is opened when the
    ASGI lifespan starts and closed when it ends; requests arriving
    without a running lifespan (as in tests) initialize it lazily on
    first use. The handle is shared across request threads
    (``check_same_thread=False``) and every read is serialized through
    ``data_lock``.
    """
    # init_lock guards one-time initialization (storage handle, search
    # index); data_lock serializes reads on the shared SQLite connection.
    init_lock = threading.Lock()
    data_lock = threading.Lock()

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        if getattr(app.state, "storage", None) is None:
            with init_lock:
                if getattr(app.state, "storage", None) is None:
                    app.state.storage = Storage(
                        app.state.db_path or _default_db_path(),
                        check_same_thread=False,
                    )
        storage = app.state.storage
        logger.info("TenderScout API serving %s", storage.db_path)
        try:
            removed = app.state.session_manager.cleanup_expired()
            if removed:
                logger.info("removed %d expired research session(s)", removed)
            yield
        finally:
            app.state.search_index = None
            app.state.session_manager.cleanup_expired()
            jobs = getattr(app.state, "analysis_jobs", None)
            if jobs is not None:
                jobs.shutdown()
            if getattr(app.state, "storage", None) is not None:
                app.state.storage.close()
                app.state.storage = None
            logger.info("TenderScout API shut down")

    app = FastAPI(
        title="TenderScout AI API",
        description="Read-only JSON API over the collected tender database.",
        version="0.1.0",
        lifespan=_lifespan,
    )
    # The static Vercel frontend is served from a different origin than
    # this API. The API is read-only and credential-free, so the default
    # is an open CORS policy; deployments can narrow it with a
    # comma-separated TENDERSCOUT_CORS_ORIGINS list.
    _cors_origins = [
        origin.strip()
        for origin in os.getenv("TENDERSCOUT_CORS_ORIGINS", "*").split(",")
        if origin.strip()
    ] or ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )
    app.state.db_path = db_path
    app.state.storage = None
    app.state.search_index = None
    app.state.rate_state = {}
    app.state.fetch_rate_state = {}
    app.state.session_manager = default_session_manager()

    def _job_storage() -> Storage:
        """A separate connection for the background analysis worker."""
        return Storage(
            app.state.db_path or _default_db_path(),
            check_same_thread=False,
        )

    try:
        _analysis_workers = max(
            1, int(os.environ.get("TENDERSCOUT_ANALYSIS_WORKERS", "1") or 1)
        )
    except ValueError:
        _analysis_workers = 1
    def _temporary_analysis_runner(
        storage: Any,
        opportunity_id: int,
        *,
        force: bool = False,
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        """API path: on-demand research with ephemeral session storage."""
        settings = AnalysisSettings.from_env()
        settings = replace(settings, research_agent=True)
        return analyze_opportunity_service(
            storage,
            opportunity_id,
            settings=settings,
            force=force,
            temporary=True,
            session_manager=app.state.session_manager,
            cancel_event=cancel_event,
        )

    app.state.analysis_jobs = AnalysisJobs(
        _job_storage,
        analyzer=_temporary_analysis_runner,
        max_workers=_analysis_workers,
    )

    def _check_fetch_rate(request: Request) -> None:
        """Max fetch starts per IP per minute (default 5, 0 disables)."""
        try:
            limit = int(os.environ.get("TENDERSCOUT_FETCH_RUNS_PER_MINUTE", "5") or 5)
        except ValueError:
            limit = 5
        if limit <= 0:
            return
        ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        window = 60.0
        state = app.state.fetch_rate_state
        if len(state) > 10_000:
            state = {
                key: hits
                for key, hits in state.items()
                if any(now - hit < window for hit in hits)
            }
            app.state.fetch_rate_state = state
        hits = [hit for hit in state.get(ip, []) if now - hit < window]
        if len(hits) >= limit:
            retry = max(1, int(window - (now - min(hits))) + 1)
            raise HTTPException(
                status_code=429,
                detail="too many fetch runs; try again shortly",
                headers={"Retry-After": str(retry)},
            )
        hits.append(now)
        state[ip] = hits

    def _check_fetch_concurrency(storage: Any) -> None:
        """Max active fetch runs across all requests (default 2)."""
        try:
            limit = int(os.environ.get("TENDERSCOUT_FETCH_CONCURRENT", "2") or 2)
        except ValueError:
            limit = 2
        if limit <= 0:
            return
        stale_before = (
            datetime.now(timezone.utc)
            - timedelta(seconds=FETCH_RUN_STALE_SECONDS)
        ).isoformat()
        if storage.count_active_fetch_runs(stale_before=stale_before) >= limit:
            raise HTTPException(
                status_code=429,
                detail="too many fetch runs are active; retry shortly",
                headers={"Retry-After": "10"},
            )

    def _require_analysis(request: Request) -> None:
        """Feature flag and optional shared token for the new endpoints.

        The flag is OFF by default, so the feature is not reachable on a
        normal deployment. When it is ON and a token is configured, the
        caller must send ``X-Analysis-Token``. Authentication and quota
        remain Phase C work.
        """
        if not AnalysisSettings.from_env().enabled:
            raise HTTPException(status_code=404, detail="not found")
        required = os.environ.get("TENDERSCOUT_ANALYSIS_TOKEN", "")
        if required:
            supplied = request.headers.get("x-analysis-token", "")
            if not supplied or not hmac.compare_digest(supplied, required):
                raise HTTPException(
                    status_code=401, detail="invalid analysis token"
                )
            return
        allow_open = os.environ.get(
            "TENDERSCOUT_ANALYSIS_ALLOW_UNAUTHENTICATED", ""
        ).lower() in ("1", "true", "yes", "on")
        if not allow_open:
            raise HTTPException(
                status_code=503,
                detail="analysis token is not configured",
            )

    def _analysis_payload(row: dict[str, Any]) -> dict[str, Any]:
        """Stored analysis row as the UI's status/result object."""
        result = _json_object(row.get("result"))
        sources = _json_object(row.get("sources"))
        fields = result.get("fields") if isinstance(result.get("fields"), dict) else {}
        summary = fields.get("summary") or {}
        return {
            "opportunity_id": row.get("opportunity_id"),
            "status": row.get("status") or "pending",
            "stage": row.get("stage"),
            "error": row.get("error_message"),
            "provider": row.get("provider"),
            "model": row.get("model"),
            "updated_at": row.get("updated_at"),
            "session_id": row.get("research_session_id"),
            "session_expires_at": row.get("research_expires_at"),
            "research": _json_object(row.get("research_progress")),
            "summary": summary.get("value") if isinstance(summary, dict) else None,
            "fields": fields,
            "notes": sources.get("notes") or [],
            "source_url": sources.get("page_url"),
            "documents": sources.get("documents") or [],
        }

    @app.exception_handler(FtsUnavailableError)
    async def _fts_unavailable_handler(
        request: Any, exc: FtsUnavailableError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": f"Full-text search unavailable: {exc}"},
        )

    @app.exception_handler(sqlite3.DatabaseError)
    async def _database_error_handler(
        request: Any, exc: sqlite3.DatabaseError
    ) -> JSONResponse:
        logger.exception("database error serving %s", request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal database error."},
        )

    def _rate_limit_settings() -> tuple[int, int]:
        """(max_requests, window_seconds); 0 disables the limiter."""
        raw = os.environ.get("TENDERSCOUT_RATE_LIMIT", "300")
        try:
            max_requests = int(raw)
        except ValueError:
            max_requests = 300
        return max_requests, 60

    @app.middleware("http")
    async def _hardening_middleware(request: Any, call_next: Any) -> Any:
        """Security headers on every response + per-IP rate limiting.

        The limiter is a fixed 60-second window keyed by client IP
        (``TENDERSCOUT_RATE_LIMIT`` requests per window, default 300,
        0 disables it) - enough to stop scrapers without a reverse
        proxy, and it never touches the read paths themselves.
        """
        max_requests, window = _rate_limit_settings()
        if max_requests > 0:
            ip = request.client.host if request.client else "unknown"
            now = time.monotonic()
            state = app.state.rate_state
            if len(state) > 10_000:  # prune stale buckets opportunistically
                app.state.rate_state = {
                    key: bucket
                    for key, bucket in state.items()
                    if now - bucket[0] < window
                }
                state = app.state.rate_state
            bucket = state.get(ip)
            if bucket is None or now - bucket[0] >= window:
                state[ip] = [now, 1]
            else:
                bucket[1] += 1
                if bucket[1] > max_requests:
                    retry_after = int(window - (now - bucket[0])) + 1
                    response: Any = JSONResponse(
                        status_code=429,
                        content={"detail": "rate limit exceeded"},
                        headers={"Retry-After": str(retry_after)},
                    )
                    response.headers["X-Content-Type-Options"] = "nosniff"
                    response.headers["X-Frame-Options"] = "DENY"
                    return response
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    def _get_storage() -> Storage:
        """Return the shared Storage handle, initializing it lazily."""
        storage = getattr(app.state, "storage", None)
        if storage is None:
            with init_lock:
                storage = getattr(app.state, "storage", None)
                if storage is None:
                    storage = Storage(
                        app.state.db_path or _default_db_path(),
                        check_same_thread=False,
                    )
                    app.state.storage = storage
        return storage

    def _source_ids_for_kinds(kinds: list[str] | None) -> list[int] | None:
        """Source ids whose registry kind is one of ``kinds``.

        ``None`` (no filter) stays ``None``; a list that matches no
        registered source returns ``[]``, which the storage layer turns
        into "no rows" instead of silently ignoring the filter.
        """
        if not kinds:
            return None
        wanted = set(kinds)
        adapter_types = {
            spec.adapter_type
            for spec in SOURCE_REGISTRY.values()
            if spec.source_kind in wanted
        }
        rows = _get_storage().list_sources()
        return [
            int(row["id"])
            for row in rows
            if row.get("adapter_type") in adapter_types
        ]

    def _requested_source_ids(
        source_ids: list[int] | None,
        kinds: list[str] | None,
    ) -> list[int] | None:
        """Combine picked sources with the source-family filter.

        No picked ids and no kinds means every source (``None``). With
        ids picked, the family narrows them; with only kinds, the family's
        sources are used. An empty result means "no rows", never "ignore
        the filter" (the same contract as :meth:`_source_ids_for_kinds`).
        """
        if source_ids and any(source_id < 1 for source_id in source_ids):
            # Query(ge=1) cannot validate list items on this FastAPI
            # version, so the repeated parameter is checked here.
            raise HTTPException(
                status_code=422, detail="source_id must be at least 1"
            )
        kind_ids = _source_ids_for_kinds(kinds)
        if not source_ids:
            return kind_ids
        if kind_ids is None:
            return list(source_ids)
        allowed = set(kind_ids)
        return [source_id for source_id in source_ids if source_id in allowed]

    def _get_index() -> SearchIndex:
        """Return the shared FTS5 index, creating it on first use.

        Raises :class:`FtsUnavailableError` (-> HTTP 503) when the
        SQLite build has no FTS5 support.
        """
        index = getattr(app.state, "search_index", None)
        if index is None:
            with init_lock:
                index = getattr(app.state, "search_index", None)
                if index is None:
                    try:
                        index = SearchIndex(_get_storage())
                    except RuntimeError as exc:
                        raise FtsUnavailableError(str(exc)) from exc
                    app.state.search_index = index
        return index

    def _query_opportunities(
        *,
        limit: int,
        offset: int,
        source_id: int | None,
        source_ids: list[int] | None = None,
        source_kinds: list[str] | None = None,
        location: str | None,
        deadline_before: datetime | None,
        deadline_after: Any,
        category: str | None = None,
        organization: str | None = None,
        province: str | None = None,
        sector: str | None = None,
        department: str | None = None,
        deadline_from: str | None = None,
        deadline_to: str | None = None,
        procurement_type: str | None = None,
        sort: str = "newest",
        include_duplicates: bool = False,
        exclude_expired: datetime | None = None,
        exclude: str | None = None,
        status: str | None = None,
        buyer: str | None = None,
    ) -> OpportunityPage:
        """Shared read path for GET /opportunities and the POST filter.

        The source-family filter resolves to source ids inside the lock:
        that lookup reads the sources table on the same shared SQLite
        connection, so doing it outside the lock races with other
        requests (an intermittent ``IndexError`` from sqlite3).
        """
        with data_lock:
            storage = _get_storage()
            source_ids = _requested_source_ids(source_ids, source_kinds)
            rows = storage.list_opportunities(
                limit=limit,
                offset=offset,
                source_id=source_id,
                source_ids=source_ids,
                location=location,
                deadline_before=deadline_before,
                deadline_after=deadline_after,
                category=category,
                organization=organization,
                province=province,
                sector=sector,
                department=department,
                deadline_from=deadline_from,
                deadline_to=deadline_to,
                primary_only=not include_duplicates,
                procurement_type=procurement_type,
                sort=sort,
                exclude_expired=exclude_expired,
                exclude=exclude,
                status=status,
                buyer=buyer,
            )
            total = storage.count_opportunities(
                source_id=source_id,
                source_ids=source_ids,
                location=location,
                deadline_before=deadline_before,
                deadline_after=deadline_after,
                category=category,
                organization=organization,
                province=province,
                sector=sector,
                department=department,
                deadline_from=deadline_from,
                deadline_to=deadline_to,
                primary_only=not include_duplicates,
                procurement_type=procurement_type,
                exclude_expired=exclude_expired,
                exclude=exclude,
                status=status,
                buyer=buyer,
            )
        return OpportunityPage(
            total=total,
            limit=limit,
            offset=offset,
            opportunities=[OpportunityOut(**row) for row in rows],
        )

    @app.get("/", tags=["meta"])
    def root(request: Request) -> Any:
        """Service descriptor; browsers are pointed at the web app.

        Machine clients (no ``text/html`` in ``Accept``) receive the JSON
        endpoint index below. A browser opening the bare production API
        domain is redirected to the human-facing UI instead of being
        shown a wall of JSON.
        """
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            return RedirectResponse(_WEB_APP_URL, status_code=307)
        return {
            "name": "TenderScout AI API",
            "version": "0.1.0",
            "mode": "read-only",
            "endpoints": {
                "health": "/health",
                "sources": "/sources",
                "coverage": "/coverage",
                "locations": "/locations",
                "categories": "/categories",
                "provinces": "/provinces",
                "procurement_types": "/procurement_types",
                "sectors": "/sectors",
                "departments": "/departments",
                "facets": "/facets",
                "opportunities": "/opportunities",
                "opportunity_query": "POST /opportunities/query",
                "opportunity": "/opportunities/{opportunity_id}",
                "opportunity_duplicates": "/opportunities/{opportunity_id}/duplicates",
                "opportunity_analysis": "/opportunities/{opportunity_id}/analysis",
                "opportunity_fetch_start": "POST /opportunities/{opportunity_id}/fetch/start",
                "opportunity_fetch_document": "POST /opportunities/{opportunity_id}/fetch/document",
                "opportunity_fetch_finish": "POST /opportunities/{opportunity_id}/fetch/finish",
                "opportunity_chat": "POST /opportunities/{opportunity_id}/chat",
                "notifications": "/notifications",
                "preferences": "GET/PUT /profiles/{user_id}/preferences",
                "search": "/search?q=QUERY",
                "alerts": "/alerts?user_id=USER_ID",
                "matches": "/matches?user_id=USER_ID",
                "docs": "/docs",
            },
        }

    @app.get("/health", tags=["meta"])
    def health() -> dict[str, Any]:
        """Liveness probe with coarse row counts (no paths, no SQL)."""
        with data_lock:
            storage = _get_storage()
            return {
                "status": "ok",
                "opportunities": storage.count_opportunities(),
                "sources": len(storage.list_sources()),
            }

    @app.get("/sources", response_model=list[SourceOut], tags=["sources"])
    def list_sources() -> list[SourceOut]:
        """All registered procurement sources and their latest health.

        ``source_kind`` comes from the registry spec that owns the row's
        ``adapter_type``; a source with no registry entry reports ``None``.
        """
        with data_lock:
            rows = _get_storage().list_sources()
        kind_by_adapter = {
            spec.adapter_type: spec.source_kind
            for spec in SOURCE_REGISTRY.values()
        }
        return [
            SourceOut(
                **{
                    **row,
                    "source_kind": kind_by_adapter.get(
                        str(row.get("adapter_type"))
                    ),
                }
            )
            for row in rows
        ]

    @app.get("/coverage", response_model=list[CoverageOut], tags=["sources"])
    def coverage() -> list[CoverageOut]:
        """The requested source matrix, including blocked/login-only entries.

        Only entries with a live ``source_id`` are collectable and appear
        in the normal source filter.  Blocked entries deliberately stay
        out of ``/sources`` so they never look like a zero-result source.
        """
        with data_lock:
            rows = _get_storage().list_sources()
        by_name = {row["name"]: row for row in rows}
        result: list[CoverageOut] = []
        for spec in SOURCE_CATALOG:
            row = by_name.get(spec.source_name) if spec.source_name else None
            status = spec.status
            if row is not None:
                if row.get("active") != 1:
                    status = "Not Tested"
                elif row.get("requires_authentication") == 1:
                    status = "Login Required"
                elif row.get("robots_allowed") == 0:
                    status = "Restricted"
                elif row.get("last_status") == "failed":
                    status = "Failed"
                elif row.get("last_status") == "ok":
                    status = "Active"
                else:
                    status = "Not Tested"
            elif spec.status == "Active":
                status = "Not Tested"
            result.append(
                CoverageOut(
                    key=spec.key,
                    requested_name=spec.requested_name,
                    source_name=spec.source_name,
                    status=status,
                    url=(row.get("base_url") if row is not None else spec.url),
                    note=spec.note,
                    source_id=row.get("id") if row is not None else None,
                    last_crawled_at=(
                        row.get("last_crawled_at") if row is not None else None
                    ),
                    last_success_at=(
                        row.get("last_success_at") if row is not None else None
                    ),
                    opportunity_count=(
                        row.get("opportunity_count") if row is not None else None
                    ),
                    last_error=row.get("last_error") if row is not None else None,
                )
            )
        return result

    @app.get(
        "/opportunities", response_model=OpportunityPage, tags=["opportunities"]
    )
    def list_opportunities(
        limit: int = Query(
            20, ge=0, le=_API_LIMIT_MAX, description="Page size (0 returns no rows)."
        ),
        offset: int = Query(0, ge=0),
        source_id: list[int] | None = Query(
            None,
            description="Only tenders from these sources (repeat the "
            "parameter to pick several); omitted means every source.",
        ),
        source_kind: list[Literal["government", "corporate"]] | None = Query(
            None,
            description="Only tenders whose source is a government portal "
            "('government') or a state-owned enterprise publishing its own "
            "tenders ('corporate'). Repeat the parameter to include both; "
            "omitted means every source.",
        ),
        location: str | None = Query(
            None,
            max_length=120,
            description="Keep rows whose location contains this text "
            "(case-insensitive substring; scraped locations are free text).",
        ),
        category: str | None = Query(
            None,
            max_length=120,
            description="Keep rows whose stored category equals this value "
            "case-insensitively (use /categories for valid values).",
        ),
        organization: str | None = Query(
            None,
            max_length=160,
            description="Keep rows whose organization contains this text "
            "(case-insensitive substring).",
        ),
        province: str | None = Query(
            None,
            max_length=60,
            description="Keep rows whose stored province equals this value "
            "case-insensitively (use /provinces for valid values).",
        ),
        sector: str | None = Query(
            None,
            max_length=80,
            description="Keep rows whose stored sector equals this value "
            "case-insensitively (use /sectors for valid values).",
        ),
        department: str | None = Query(
            None,
            max_length=80,
            description="Keep rows whose stored department equals this value "
            "case-insensitively (use /departments for valid values).",
        ),
        exclude: str | None = Query(
            None,
            max_length=700,
            description="Comma-separated words to hide (max 10); a tender "
            "drops out when a term appears in title, description or "
            "category, never because of the buyer name.",
        ),
        status: Literal["open", "closing", "closed"] | None = Query(
            None,
            description="open = no deadline or future; closing = next 7 "
            "days; closed = deadline passed.",
        ),
        buyer: str | None = Query(
            None,
            max_length=160,
            description="Buyer typeahead: substring on the organisation name.",
        ),
        deadline_from: str | None = Query(
            None,
            pattern=r"^\d{4}-\d{2}-\d{2}$",
            description="Only deadlines on or after this date (YYYY-MM-DD, "
            "inclusive on the deadline's Pakistan-local date; undated rows drop out).",
        ),
        deadline_to: str | None = Query(
            None,
            pattern=r"^\d{4}-\d{2}-\d{2}$",
            description="Only deadlines on or before this date (YYYY-MM-DD, "
            "inclusive; undated rows drop out).",
        ),
        deadline_before: datetime | None = Query(
            None,
            description="Only rows with a deadline strictly before this datetime.",
        ),
        deadline_after: datetime | None = Query(
            None,
            description="Only rows with a strictly later deadline; rows without "
            "a deadline then drop out (use POST /opportunities/query to keep them).",
        ),
        procurement_type: str | None = Query(
            None,
            max_length=80,
            description="Keep rows whose stored procurement type equals this "
            "value case-insensitively (use /procurement_types for valid values).",
        ),
        sort: Literal["newest", "closing"] = Query(
            "newest",
            description="newest = insertion order (default); "
            "closing = soonest deadline first, undated rows last.",
        ),
        include_duplicates: bool = Query(
            False,
            description="By default one row per tender notice (the same notice "
            "posted on several sources collapses to the primary listing). Set "
            "true to include every duplicate row.",
        ),
        include_expired: bool = Query(
            False,
            description="Deprecated and ignored: expired tenders are never "
            "returned.",
        ),
    ) -> OpportunityPage:
        """Page of tenders, one row per notice by default.

        ``sort=closing`` orders by soonest deadline (undated rows
        last); ``include_duplicates=true`` is the internal/admin view
        that shows the same notice as reported by every source.
        """
        return _query_opportunities(
            limit=limit,
            offset=offset,
            source_id=None,
            location=location,
            category=category,
            organization=organization,
            province=province,
            sector=sector,
            department=department,
            deadline_from=deadline_from,
            deadline_to=deadline_to,
            deadline_before=deadline_before,
            deadline_after=(
                deadline_after if deadline_after is not None else NULL_DEADLINE_FILTER
            ),
            procurement_type=procurement_type,
            exclude=exclude,
            buyer=buyer,
            status=status,
            sort=sort,
            include_duplicates=include_duplicates,
            source_ids=source_id,
            source_kinds=source_kind,
            # Expired tenders are never shown, whatever filters or
            # include_expired are passed.
            exclude_expired=datetime.now(timezone.utc),
        )

    @app.get("/locations", response_model=list[str], tags=["opportunities"])
    def list_locations(
        include_all: bool = False,
        province: str | None = Query(
            None,
            max_length=60,
            description="Only cities in this province (use /provinces for "
            "valid values); omitted means every province.",
        ),
    ) -> list[str]:
        """City filter facet.

        By default: distinct location strings currently in the database
        (opaque scraped text). With ``include_all=true`` the canonical
        list of Pakistani cities is merged in, so the dropdown is complete
        even before every source has supplied a location.
        """
        with data_lock:
            stored = _get_storage().list_distinct_locations()
        if not province:
            if not include_all:
                return stored
            merged: dict[str, str] = {
                city.lower(): city for city in all_cities()
            }
            for value in stored:
                # Stored locations are free text ("karachi, pakistan"); fold
                # each one onto the canonical city name so the dropdown does
                # not list the same city twice under different spellings.
                city = find_city(value)
                if city:
                    merged.setdefault(city.lower(), city)
            return sorted(merged.values(), key=str.lower)

        canonical = normalize_province(province)
        if canonical is None:
            # An unrecognised province cannot own any city; answering the
            # whole country would contradict the province filter.
            return []
        in_province = {
            city.lower() for city in cities_for_province(canonical)
        }
        if not include_all:
            # Raw stored values that belong to the province (the value the
            # city filter will send back, unchanged).
            return [
                value
                for value in stored
                if (find_city(value) or "").lower() in in_province
                or normalize_province(value) == canonical
            ]
        merged = {city.lower(): city for city in cities_for_province(canonical)}
        for value in stored:
            city = find_city(value)
            if city and city.lower() in in_province:
                merged.setdefault(city.lower(), city)
        return sorted(merged.values(), key=str.lower)

    @app.get("/categories", response_model=list[str], tags=["opportunities"])
    def list_categories() -> list[str]:
        """Distinct stored categories (facet for the category filter;
        values are opaque scraped labels, lowercase)."""
        with data_lock:
            return _get_storage().list_distinct_categories()

    @app.get("/provinces", response_model=list[str], tags=["opportunities"])
    def list_provinces(include_all: bool = False) -> list[str]:
        """Province filter facet.

        By default: distinct stored provinces, lowercase. With
        ``include_all=true`` every Pakistani province is always listed
        (canonical spelling) and stored aliases are folded onto the
        canonical name, so the filter is usable on a new database too.
        """
        with data_lock:
            stored = _get_storage().list_distinct_provinces()
        if not include_all:
            return stored
        canonical = provinces_for_filter()
        merged: dict[str, str] = {
            name.lower(): name for name in canonical
        }
        extras: set[str] = set()
        for value in stored:
            canonical_name = normalize_province(value)
            if canonical_name:
                merged.setdefault(canonical_name.lower(), canonical_name)
            else:
                text = (value or "").strip()
                if text:
                    extras.add(text.title())
        return canonical + sorted(extras, key=str.lower)

    @app.get("/sectors", response_model=list[str], tags=["opportunities"])
    def list_sectors() -> list[str]:
        """Distinct stored sectors (facet for the sector filter)."""
        with data_lock:
            return _get_storage().list_distinct_sectors()

    @app.get("/departments", response_model=list[str], tags=["opportunities"])
    def list_departments() -> list[str]:
        """Distinct stored departments (facet for the department filter)."""
        with data_lock:
            return _get_storage().list_distinct_departments()

    @app.get("/procurement_types", response_model=list[str], tags=["opportunities"])
    def list_procurement_types() -> list[str]:
        """Distinct stored procurement types, most common first (facet
        for the procurement_type filter; values are scraped labels)."""
        with data_lock:
            return _get_storage().list_distinct_procurement_types()

    @app.get("/facets", response_model=FacetsOut, tags=["opportunities"])
    def facets(
        q: str | None = Query(
            None,
            min_length=1,
            max_length=256,
            description="Only offer options present in the tenders this "
            "keyword matches (same strict query as GET /search), so a "
            "dropdown never lists a value the search results lack.",
        ),
        source_id: list[int] | None = Query(
            None,
            description="Restrict the facet options to these sources "
            "(repeat the parameter to pick several); omitted means every "
            "source.",
        ),
        source_kind: list[Literal["government", "corporate"]] | None = Query(
            None,
            description="Restrict the facet options to one source family; "
            "repeat to include both.",
        ),
        location: str | None = Query(None, max_length=120),
        category: str | None = Query(None, max_length=120),
        province: str | None = Query(None, max_length=60),
        sector: str | None = Query(None, max_length=80),
        department: str | None = Query(None, max_length=80),
        procurement_type: str | None = Query(None, max_length=80),
        exclude: str | None = Query(None, max_length=700),
        status: Literal["open", "closing", "closed"] | None = Query(None),
        buyer: str | None = Query(None, max_length=160),
        deadline_from: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        deadline_to: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        include_duplicates: bool = Query(False),
        include_expired: bool = Query(
            False,
            description="Deprecated and ignored: expired tenders are never "
            "offered in facets.",
        ),
    ) -> FacetsOut:
        """Filter options that still have matches under the other filters.

        Each list leaves its own filter out (so the current choice stays
        selectable) and applies every other filter ``GET /opportunities``
        would apply, including the live-only default. ``q`` narrows every
        list to the keyword's matches, using the same translation as
        ``GET /search``. The UI feeds these lists to its dropdowns, so
        every combination a user can build returns at least one tender.
        """
        if q and not isinstance(_get_storage(), PostgresStorage):
            # The keyword scope reads the FTS index, which is created on
            # first use; make sure it exists before the facet queries run.
            _get_index()
        exclude_expired = datetime.now(timezone.utc)
        with data_lock:
            source_ids = _requested_source_ids(source_id, source_kind)
            raw = _get_storage().list_facets(
                source_id=None,
                source_ids=source_ids,
                location=location,
                category=category,
                province=province,
                sector=sector,
                                department=department,
                procurement_type=procurement_type,
                keyword=q,
                deadline_from=deadline_from,
                deadline_to=deadline_to,
                primary_only=not include_duplicates,
                exclude_expired=exclude_expired,
                exclude=exclude,
                status=status,
                buyer=buyer,
            )
            
        # Province and city facets are stored as free text; answer the
        # canonical spellings the filter accepts back, without duplicates.
        provinces: list[str] = []
        for value in raw["provinces"]:
            name = normalize_province(value) or value.title()
            if name not in provinces:
                provinces.append(name)
        locations: list[str] = []
        location_counts: dict[str, int] = {}
        raw_location_counts = (raw.get("counts") or {}).get("locations", {})
        for value in raw["locations"]:
            name = find_city(value) or value
            if name not in locations:
                locations.append(name)
            location_counts[name] = location_counts.get(name, 0) + int(
                raw_location_counts.get(value, 0)
            )
        counts = {
            key: dict(value)
            for key, value in (raw.get("counts") or {}).items()
            if key != "locations"
        }
        counts["locations"] = location_counts
        return FacetsOut(
            provinces=sorted(provinces, key=str.lower),
            locations=sorted(locations, key=str.lower),
            categories=raw["categories"],
            sectors=raw["sectors"],
            departments=raw["departments"],
            procurement_types=raw["procurement_types"],
            source_ids=raw["source_ids"],
            counts=counts,
        )

    @app.post(
        "/opportunities/query",
        response_model=OpportunityPage,
        tags=["opportunities"],
    )
    def query_opportunities(body: OpportunityFilter) -> OpportunityPage:
        """Filter opportunities with a JSON body.

        Identical to ``GET /opportunities`` but ``deadline_after`` is
        tri-state (see :class:`OpportunityFilter`).
        """
        if body.deadline_after is None:
            deadline_after: Any = NULL_DEADLINE_FILTER
        elif body.deadline_after is False:
            deadline_after = None  # hide rows without a deadline
        else:
            deadline_after = body.deadline_after
        return _query_opportunities(
            limit=body.limit,
            offset=body.offset,
            source_id=body.source_id,
            location=body.location,
            category=body.category,
            organization=body.organization,
            province=body.province,
            sector=body.sector,
            department=body.department,
            deadline_from=body.deadline_from,
            deadline_to=body.deadline_to,
            deadline_before=body.deadline_before,
            deadline_after=deadline_after,
            procurement_type=body.procurement_type,
            exclude=body.exclude,
            status=body.status,
            buyer=body.buyer,
            sort=body.sort,
            include_duplicates=body.include_duplicates,
            source_kinds=body.source_kind,
            exclude_expired=datetime.now(timezone.utc),
        )

    @app.get(
        "/opportunities/{opportunity_id}",
        response_model=OpportunityDetailOut,
        tags=["opportunities"],
    )
    def get_opportunity(
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> OpportunityDetailOut:
        """One opportunity with its documents and update history."""
        with data_lock:
            storage = _get_storage()
            row = storage.get_opportunity(opportunity_id)
            if row is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
            documents = storage.get_documents(opportunity_id)
            documents_root = Path(
                os.environ.get("TENDERSCOUT_DOCUMENTS_DIR") or DOCUMENTS_DIR
            )
            for item in documents:
                relative = item.get("storage_path")
                item["stored"] = bool(relative) and resolve_document_path(
                    str(relative), documents_root
                ).is_file()
                item["warnings"] = _warnings_list(item.get("warnings"))
            updates = storage.get_updates(opportunity_id)
            extracted = storage.get_extracted_fields(opportunity_id)
            fetched_details = storage.get_opportunity_detail_fields(opportunity_id)
        return OpportunityDetailOut(
            **row,
            documents=[DocumentOut(**doc) for doc in documents],
            updates=[UpdateOut(**upd) for upd in updates],
            extracted_fields=[
                ExtractedFieldOut(**field) for field in extracted
            ],
            fetched_details=[
                FetchedDetailOut(**detail) for detail in fetched_details
            ],
        )

    @app.get("/documents/{document_id}/file", tags=["documents"])
    def document_file(
        document_id: int = FastAPIPath(..., ge=1),
    ) -> FileResponse:
        """Download the stored copy of an attached document.

        Only files the collector already stored are served; the original
        source URL stays the primary link. The path comes from the database
        and is checked to stay inside the documents root.
        """
        with data_lock:
            doc = _get_storage().get_document(document_id)
        storage_path = doc.get("storage_path") if doc else None
        if not doc or not storage_path:
            raise HTTPException(status_code=404, detail="stored file not found")
        root = Path(
            os.environ.get("TENDERSCOUT_DOCUMENTS_DIR") or DOCUMENTS_DIR
        ).resolve()
        path = resolve_document_path(str(storage_path), root).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            raise HTTPException(
                status_code=404, detail="stored file not found"
            ) from None
        if not path.is_file():
            raise HTTPException(status_code=404, detail="stored file not found")
        filename = str(doc.get("filename") or path.name)
        media_type = mimetypes.guess_type(filename)[0]
        if media_type is None:
            # Source filenames are often query strings ("pdf?file=...").
            with path.open("rb") as handle:
                head = handle.read(5)
            if head.startswith(b"%PDF"):
                media_type = "application/pdf"
                if not filename.lower().endswith(".pdf"):
                    filename += ".pdf"
        media_type = media_type or "application/octet-stream"
        return FileResponse(path, filename=filename, media_type=media_type)

    @app.post(
        "/opportunities/{opportunity_id}/sector-correction",
        tags=["opportunities"],
    )
    def correct_sector(
        body: SectorCorrectionIn,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> dict[str, Any]:
        """Override the industry of one tender (user correction).

        The correction is stored with the old value and applied at once;
        ``--reclassify-sector`` never overwrites a user correction.
        """
        canonical = {label.lower(): label for label in SECTOR_LABELS}.get(
            body.sector.strip().lower()
        )
        if canonical is None:
            raise HTTPException(
                status_code=422,
                detail=f"unknown sector; use one of: {', '.join(SECTOR_LABELS)}",
            )
        with data_lock:
            result = _get_storage().add_sector_correction(
                opportunity_id, user_id=body.user_id, new_sector=canonical
            )
        if result is None:
            raise HTTPException(
                status_code=404,
                detail=f"opportunity {opportunity_id} not found",
            )
        return result

    @app.get(
        "/opportunities/{opportunity_id}/analysis",
        response_model=AnalysisOut,
        tags=["opportunities"],
    )
    def get_opportunity_analysis(
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> AnalysisOut:
        """AI analysis of one opportunity (404 until the worker ran)."""
        with data_lock:
            storage = _get_storage()
            if storage.get_opportunity(opportunity_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
            analysis = storage.get_opportunity_ai(opportunity_id)
            if analysis is None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"no analysis for opportunity {opportunity_id} yet "
                        "(run the collector's AI pass)"
                    ),
                )
        return AnalysisOut(**analysis)

    @app.post("/opportunities/{opportunity_id}/analysis", tags=["analysis"])
    def start_tender_analysis(
        request: Request,
        body: TenderAnalysisRequest,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> JSONResponse:
        """Read this tender's page and documents in the background.

        The URL comes from the stored row; the client sends only the id.
        Returns 202 at once, then ``GET .../analysis/run`` reports each
        stage. A second start while a run is active is a no-op.
        """
        _require_analysis(request)
        with data_lock:
            storage = _get_storage()
            if storage.get_opportunity(opportunity_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
            already_running = app.state.analysis_jobs.is_running(opportunity_id)
            if not already_running:
                # Another API worker/process may hold a fresh running
                # claim in the database. Do not overwrite it with
                # "pending" or start a duplicate job.
                row = storage.get_tender_analysis(opportunity_id) or {}
                stale_before = (
                    datetime.now(timezone.utc)
                    - timedelta(seconds=AnalysisSettings.from_env().lock_seconds)
                ).isoformat()
                foreign_running = (
                    row.get("status") == "running"
                    and str(row.get("updated_at") or "") > stale_before
                )
                if foreign_running:
                    return JSONResponse(
                        status_code=202,
                        content={
                            "opportunity_id": opportunity_id,
                            "status": "running",
                            "started": False,
                        },
                    )
                storage.upsert_tender_analysis(
                    opportunity_id, status="pending", stage="queued"
                )
        started = app.state.analysis_jobs.start(
            opportunity_id, force=body.force
        )
        return JSONResponse(
            status_code=202,
            content={
                "opportunity_id": opportunity_id,
                "status": "queued" if started else "running",
                "started": started,
            },
        )

    @app.get("/opportunities/{opportunity_id}/analysis/run", tags=["analysis"])
    def get_tender_analysis(
        request: Request,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> dict[str, Any]:
        """Stored progress and result for one selected-tender analysis."""
        _require_analysis(request)
        with data_lock:
            storage = _get_storage()
            if storage.get_opportunity(opportunity_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
            row = storage.get_tender_analysis(opportunity_id)
        if row is None:
            return {
                "opportunity_id": opportunity_id,
                "status": "not_started",
                "stage": None,
                "error": None,
                "summary": None,
                "fields": {},
                "notes": [],
                "documents": [],
            }
        payload = _analysis_payload(row)
        payload["running"] = app.state.analysis_jobs.is_running(opportunity_id)
        return payload

    @app.get("/opportunities/{opportunity_id}/documents", tags=["analysis"])
    def list_tender_documents(
        request: Request,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> dict[str, Any]:
        """Document links found for this tender, with access and read state."""
        _require_analysis(request)
        with data_lock:
            storage = _get_storage()
            if storage.get_opportunity(opportunity_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
            rows = storage.get_documents(opportunity_id)
        keys = (
            "id",
            "url",
            "filename",
            "mime_type",
            "byte_size",
            "content_hash",
            "fetched_at",
            "extraction_status",
            "page_count",
            "extraction_method",
            "discovered_label",
            "access_status",
            "access_reason",
            "discovered_at",
            "duplicate_of",
        )
        documents = []
        for row in rows:
            item = {key: row.get(key) for key in keys if key in row}
            item["warnings"] = _warnings_list(row.get("warnings"))
            documents.append(item)
        return {"opportunity_id": opportunity_id, "documents": documents}

    @app.post("/opportunities/{opportunity_id}/fetch/start", tags=["analysis"])
    def start_tender_fetch(
        request: Request,
        body: TenderFetchRequest,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> dict[str, Any]:
        """Read the stored source page, save details and list candidates."""
        _require_analysis(request)
        _check_fetch_rate(request)
        storage = _job_storage()
        try:
            if storage.get_opportunity(opportunity_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
            _check_fetch_concurrency(storage)
            try:
                return start_fetch_service(
                    storage, opportunity_id, force=body.force
                )
            except DiscoveryError as exc:
                raise HTTPException(status_code=502, detail=exc.reason) from exc
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            storage.close()

    @app.post(
        "/opportunities/{opportunity_id}/fetch/document", tags=["analysis"]
    )
    def fetch_tender_document(
        request: Request,
        body: TenderFetchDocumentRequest,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> dict[str, Any]:
        """Download, extract and store one candidate file of a fetch run."""
        _require_analysis(request)
        storage = _job_storage()
        try:
            try:
                return fetch_document_service(
                    storage,
                    opportunity_id,
                    body.run_id,
                    body.candidate_index,
                )
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except IndexError as exc:
                raise HTTPException(
                    status_code=400, detail="candidate_index is out of range"
                ) from exc
        finally:
            storage.close()

    @app.post("/opportunities/{opportunity_id}/fetch/finish", tags=["analysis"])
    def finish_tender_fetch(
        request: Request,
        body: TenderFetchFinishRequest,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> dict[str, Any]:
        """Index stored pages for chat and save the analysis."""
        _require_analysis(request)
        storage = _job_storage()
        try:
            try:
                return finish_fetch_service(storage, opportunity_id, body.run_id)
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            storage.close()

    @app.post("/opportunities/{opportunity_id}/chat", tags=["analysis"])
    def ask_tender_question(
        request: Request,
        body: TenderChatRequest,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> dict[str, Any]:
        """Answer one question from this tender's stored pages only."""
        _require_analysis(request)
        with data_lock:
            storage = _get_storage()
            if storage.get_opportunity(opportunity_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
        # Chat writes its two messages. Give it its own connection so it
        # never shares the API's read connection with another request.
        chat_storage = _job_storage()
        try:
            return tender_chat_service(
                chat_storage,
                opportunity_id,
                body.question,
                user_id=body.user_id,
            )
        finally:
            chat_storage.close()

    @app.post(
        "/opportunities/{opportunity_id}/analysis/cancel", tags=["analysis"]
    )
    def cancel_tender_analysis(
        request: Request,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> dict[str, Any]:
        """Request cooperative cancellation of an active analysis job."""
        _require_analysis(request)
        with data_lock:
            storage = _get_storage()
            if storage.get_opportunity(opportunity_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
        cancelled = app.state.analysis_jobs.cancel(opportunity_id)
        if cancelled:
            with data_lock:
                storage = _get_storage()
                storage.upsert_tender_analysis(
                    opportunity_id,
                    status="cancelled",
                    stage="cancelled",
                    error_message="cancelled by user",
                )
        return {
            "opportunity_id": opportunity_id,
            "cancelled": cancelled,
            "status": "cancelled" if cancelled else "not_running",
        }

    @app.post(
        "/opportunities/{opportunity_id}/analysis/cleanup", tags=["analysis"]
    )
    def cleanup_tender_analysis(
        request: Request,
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> dict[str, Any]:
        """Delete this tender's temporary research session immediately."""
        _require_analysis(request)
        with data_lock:
            storage = _get_storage()
            if storage.get_opportunity(opportunity_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
            row = storage.get_tender_analysis(opportunity_id) or {}
        session_id = row.get("research_session_id")
        deleted = bool(
            session_id and app.state.session_manager.delete(str(session_id))
        )
        with data_lock:
            storage = _get_storage()
            storage.upsert_tender_analysis(
                opportunity_id,
                status="expired" if deleted else str(row.get("status") or "pending"),
                stage="expired" if deleted else row.get("stage"),
                research_progress=json.dumps(
                    {"status": "expired" if deleted else "not_started"}
                ),
            )
        return {
            "opportunity_id": opportunity_id,
            "session_id": session_id,
            "deleted": deleted,
        }

    @app.get(
        "/opportunities/{opportunity_id}/duplicates",
        response_model=list[DuplicateOut],
        tags=["opportunities"],
    )
    def get_opportunity_duplicates(
        opportunity_id: int = FastAPIPath(..., ge=1),
    ) -> list[DuplicateOut]:
        """The same tender notice as published by other sources.

        The dedup pass groups notices it believes are identical (same
        reference number/title across sources); ``/opportunities``
        shows the primary row only, this endpoint surfaces the group.
        Answers an empty list for ungrouped rows.
        """
        with data_lock:
            storage = _get_storage()
            if storage.get_opportunity(opportunity_id) is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"opportunity {opportunity_id} not found",
                )
            rows = storage.list_duplicates(opportunity_id)
        return [DuplicateOut(**row) for row in rows]

    @app.get("/alerts", response_model=list[AlertOut], tags=["alerts"])
    def list_alerts(
        user_id: str = Query(
            ..., min_length=1, max_length=128, description="Alert owner."
        ),
        unread_only: bool = Query(False, description="Only unread alerts."),
        limit: int = Query(50, ge=1, le=_API_LIMIT_MAX),
    ) -> list[AlertOut]:
        """Newest alerts for one user (read-only; mark-read is external)."""
        with data_lock:
            rows = _get_storage().list_alerts(
                user_id, unread_only=unread_only, limit=limit
            )
        return [AlertOut(**row) for row in rows]

    @app.get("/matches", response_model=list[MatchOut], tags=["matches"])
    def list_matches(
        user_id: str = Query(..., min_length=1, max_length=128),
        min_score: int = Query(0, ge=0, le=100),
        limit: int = Query(50, ge=1, le=_API_LIMIT_MAX),
    ) -> list[MatchOut]:
        """Best relevance matches for one user, score-descending."""
        with data_lock:
            rows = _get_storage().list_matches(
                user_id, min_score=min_score, limit=limit
            )
        return [MatchOut(**row) for row in rows]

    @app.get("/search", response_model=SearchPage, tags=["search"])
    def search(
        q: str = Query(
            ...,
            min_length=1,
            max_length=256,
            description="Free text: every word must match, the last word "
            "matches as a prefix. Punctuation-only queries match nothing.",
        ),
        limit: int = Query(20, ge=0, le=_API_LIMIT_MAX),
        offset: int = Query(0, ge=0),
        include_duplicates: bool = Query(
            False,
            description="By default one hit per tender notice (duplicate "
            "rows collapse to their primary listing). Set true to include "
            "every duplicate row.",
        ),
        source_id: list[int] | None = Query(
            None,
            description="Only tenders from these sources (repeat the "
            "parameter to pick several); combined with the keyword and "
            "every other filter.",
        ),
        source_kind: list[Literal["government", "corporate"]] | None = Query(
            None,
            description="Only tenders from government portals "
            "('government') or state-owned enterprises ('corporate'); "
            "repeat the parameter to include both.",
        ),
        location: str | None = Query(
            None,
            max_length=120,
            description="Keep hits whose stored location contains this text "
            "(city filter); hits without a stored location match on their "
            "title, organization or description instead.",
        ),
        category: str | None = Query(
            None,
            max_length=120,
            description="Keep hits whose stored category equals this value "
            "case-insensitively.",
        ),
        organization: str | None = Query(
            None,
            max_length=160,
            description="Keep hits whose organization contains this text.",
        ),
        province: str | None = Query(
            None,
            max_length=60,
            description="Keep hits whose stored province equals this value "
            "case-insensitively.",
        ),
        sector: str | None = Query(
            None, max_length=80, description="Exact stored sector."
        ),
        department: str | None = Query(
            None, max_length=80, description="Exact stored department."
        ),
        procurement_type: str | None = Query(
            None, max_length=80, description="Exact stored procurement type."
        ),
        exclude: str | None = Query(
            None,
            max_length=700,
            description="Comma-separated words to hide (max 10); a hit "
            "drops out when a term appears in its title, description or "
            "category, never because of the buyer name.",
        ),
        status: Literal["open", "closing", "closed"] | None = Query(None),
        buyer: str | None = Query(None, max_length=160),
        deadline_from: str | None = Query(
            None,
            pattern=r"^\d{4}-\d{2}-\d{2}$",
            description="Only deadlines on or after this date (YYYY-MM-DD).",
        ),
        deadline_to: str | None = Query(
            None,
            pattern=r"^\d{4}-\d{2}-\d{2}$",
            description="Only deadlines on or before this date (YYYY-MM-DD).",
        ),
        include_expired: bool = Query(
            False,
            description="Deprecated and ignored: expired tenders are never "
            "returned in search.",
        ),
    ) -> SearchPage:
        """Full-text search (FTS5 bm25-ranked; lower rank = better).

        Every browse filter is accepted too, so a keyword search narrows
        inside the active province / city / category / sector /
        department / source / deadline selection instead of ignoring it;
        the ranked hits and the ``total`` both honour the same filters.

        Postgres-backed deployments (``DATABASE_URL``) have no FTS5;
        the route falls back to :meth:`PostgresStorage.search` with the
        same strict query contract (every word must match, the last
        word matches as a prefix). Like the browse list, search never
        surfaces a tender whose deadline has already passed.
        """
        primary_only = not include_duplicates
        exclude_expired = datetime.now(timezone.utc)
        storage = _get_storage()
        if isinstance(storage, PostgresStorage):
            with data_lock:
                requested_ids = _requested_source_ids(source_id, source_kind)
                clause, params = storage._opportunity_filter_params(
                    source_id=None,
                    source_ids=requested_ids,
                    deadline_before=None,
                    deadline_after=NULL_DEADLINE_FILTER,
                    location=location,
                    category=category,
                    organization=organization,
                    province=province,
                    sector=sector,
                    department=department,
                    deadline_from=deadline_from,
                    deadline_to=deadline_to,
                    primary_only=False,
                    procurement_type=procurement_type,
                    exclude=exclude,
                    status=status,
                    buyer=buyer,
                )
                total = storage.search_count(
                    q,
                    primary_only=primary_only,
                    exclude_expired=exclude_expired,
                    filter_clause=clause or None,
                    filter_params=params,
                )
                results = storage.search(
                    q,
                    limit=limit,
                    offset=offset,
                    primary_only=primary_only,
                    exclude_expired=exclude_expired,
                    filter_clause=clause or None,
                    filter_params=params,
                )
            return SearchPage(
                query=q,
                total=total,
                limit=limit,
                offset=offset,
                results=[SearchHitOut(**vars(hit)) for hit in results],
            )
        index = _get_index()
        try:
            with data_lock:
                # Resolve the source-family filter and build the browse
                # WHERE clause inside the lock: both read the sources/
                # opportunities tables on the shared SQLite connection.
                filter_clause, filter_params = storage.opportunity_filter_clause(
                    source_id=None,
                    source_ids=_requested_source_ids(source_id, source_kind),
                    deadline_before=None,
                    deadline_after=NULL_DEADLINE_FILTER,
                    location=location,
                    category=category,
                    organization=organization,
                    province=province,
                    sector=sector,
                    department=department,
                    deadline_from=deadline_from,
                    deadline_to=deadline_to,
                    procurement_type=procurement_type,
                    exclude=exclude,
                    status=status,
                    buyer=buyer,
                    primary_only=False,
                )
                results = index.search(
                    q,
                    limit=limit,
                    offset=offset,
                    primary_only=primary_only,
                    exclude_expired=exclude_expired,
                    filter_clause=filter_clause or None,
                    filter_params=filter_params,
                )
                total = index.count(
                    q,
                    primary_only=primary_only,
                    exclude_expired=exclude_expired,
                    filter_clause=filter_clause or None,
                    filter_params=filter_params,
                )
        except ValueError as exc:
            # search() raises ValueError only for negative paging args,
            # which the ge=0 query constraints already prevent; kept as
            # a safety net so a programming slip never becomes a 500.
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return SearchPage(
            query=q,
            total=total,
            limit=limit,
            offset=offset,
            results=[SearchHitOut(**vars(hit)) for hit in results],
        )

    @app.get("/notifications", response_model=NotificationsOut, tags=["notifications"])
    def notifications(
        window_days: int = Query(
            7,
            ge=1,
            le=90,
            description="Look-back/look-ahead window in days. The UI calls "
            "this for 1/3/7/30-day buckets and picks its own thresholds.",
        ),
        since: datetime | None = Query(
            None,
            description="Only tenders first seen after this instant (the "
            "user's last visit); overrides window_days for the new feed.",
        ),
        limit: int = Query(50, ge=1, le=_API_LIMIT_MAX),
        sector: str | None = Query(None, max_length=80),
        source_id: list[int] | None = Query(None),
        buyer: str | None = Query(None, max_length=160),
        exclude: str | None = Query(None, max_length=700),
        location: str | None = Query(None, max_length=120),
    ) -> NotificationsOut:
        """"New tenders" and "closing soon" buckets.

        ``new_tenders`` are primary rows first published within the
        window (newest first); ``closing_soon`` are primary rows whose
        deadline falls within the window (soonest first). The UI uses
        these for the notifications page and the browser Notification
        API. Only primary rows appear - duplicates are never notified.

        The same industry / source / buyer / city / exclude filters as
        the browse list apply here, through the shared filter engine, so
        a notification never shows a tender the user filtered out.
        """
        with data_lock:
            storage = _get_storage()
            if isinstance(storage, PostgresStorage):
                clause, params = storage._opportunity_filter_params(
                    source_id=None,
                    source_ids=_requested_source_ids(source_id, None),
                    deadline_before=None,
                    deadline_after=NULL_DEADLINE_FILTER,
                    location=location,
                    sector=sector,
                    buyer=buyer,
                    exclude=exclude,
                    primary_only=False,
                )
            else:
                clause, params = storage.opportunity_filter_clause(
                    source_id=None,
                    source_ids=_requested_source_ids(source_id, None),
                    deadline_before=None,
                    deadline_after=NULL_DEADLINE_FILTER,
                    location=location,
                    sector=sector,
                    buyer=buyer,
                    exclude=exclude,
                    primary_only=False,
                )
            new_rows = storage.list_new_tenders(
                window_days,
                limit=limit,
                since=since,
                filter_clause=clause or None,
                filter_params=params,
            )
            closing = storage.list_closing_soon(
                window_days,
                limit=limit,
                filter_clause=clause or None,
                filter_params=params,
            )
        now_iso = datetime.now(timezone.utc).isoformat()
        return NotificationsOut(
            generated_at=now_iso,
            window_days=window_days,
            new_tenders=[OpportunityOut(**row) for row in new_rows],
            new_total=len(new_rows),
            closing_soon=[OpportunityOut(**row) for row in closing],
            closing_total=len(closing),
        )

    @app.get("/profiles/{user_id}/preferences", tags=["profiles"])
    def get_preferences(user_id: str = FastAPIPath(..., min_length=1)) -> dict[str, Any]:
        """Saved industry/source/buyer filters for one user."""
        with data_lock:
            return _get_storage().get_profile_preferences(user_id)

    @app.put("/profiles/{user_id}/preferences", tags=["profiles"])
    def put_preferences(
        body: PreferencesIn,
        user_id: str = FastAPIPath(..., min_length=1),
    ) -> dict[str, Any]:
        """Save the filters that the alert worker must also apply.

        An empty list clears that preference (match every value).
        """
        with data_lock:
            return _get_storage().save_profile_preferences(
                user_id,
                sectors=body.sectors,
                source_ids=body.source_ids,
                buyers=body.buyers,
            )

    return app


#: ASGI application for ``python -m uvicorn api:app --app-dir collector``.
app = create_app()


def _serve() -> None:
    """Run the API server directly: ``python collector/api.py``."""
    import argparse

    parser = argparse.ArgumentParser(description="TenderScout read-only API server")
    parser.add_argument(
        "--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)"
    )
    parser.add_argument(
        "--port", type=int, default=8000, help="bind port (default: 8000)"
    )
    parser.add_argument(
        "--db",
        default=None,
        help=(
            "SQLite database path (default: $TENDERSCOUT_DB_PATH or "
            "collector/tenderscout.db)"
        ),
    )
    args = parser.parse_args()

    import uvicorn

    uvicorn.run(create_app(db_path=args.db), host=args.host, port=args.port)


if __name__ == "__main__":
    _serve()
